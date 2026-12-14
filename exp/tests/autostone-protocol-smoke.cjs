// node exp/tests/autostone-protocol-smoke.cjs <dotnet> [DLL] [--opponents | --offline-json]
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');

const cwd = path.resolve(__dirname, '..');
const dotnet = process.argv[2] || 'dotnet';
const extra = process.argv.slice(3);
const snapshot = extra.find(arg => !arg.startsWith('--'));
const dll = snapshot ? path.resolve(snapshot) : path.join(cwd, 'bin/snap-v8-3/Experiment.dll');
const live = extra.includes('--offline-json');
const slot = live ? 0 : 7;
const liveRows = [];
const liveDeltaRoots = [];
const seen = { vocab: 0, mulligan: 0, step: 0, steps: 0, maxStepBatch: 0, batch: 0, multipleEndpoints: 0, singleEndpoints: 0, retries: 0 };
const sockets = new Set();
let failure;

function decode(body) {
    let offset = 0;
    const byte = () => body.readUInt8(offset++);
    const i16 = () => { const x = body.readInt16LE(offset); offset += 2; return x; };
    const i32 = () => { const x = body.readInt32LE(offset); offset += 4; return x; };
    const float = () => {
        const x = body.readFloatLE(offset);
        offset += 4;
        assert(Number.isFinite(x));
        return x;
    };
    const count = (limit) => {
        const n = i32();
        assert(n >= 0 && n <= limit);
        return n;
    };
    const ids = (n) => {
        for (let i = 0; i < n; i++) assert(i32() >= 0);
    };
    const floats = (n) => {
        for (let i = 0; i < n; i++) float();
    };

    function state() {
        assert.equal(float(), 1);
        const turn = float();
        const dense = [1, turn, ...Array.from({ length: 126 }, float)];
        for (let j = 0; j < 2; j++) {
            const n = count(256);
            ids(n);
            floats(n);
        }
        const tokens = count(128);
        assert(tokens >= 2);
        ids(tokens);
        assert.equal(byte(), 1);
        assert.equal(byte(), 2);
        for (let i = 2; i < tokens; i++) assert(byte() >= 3 && body[offset - 1] <= 8);
        assert.equal(byte(), 0);
        assert.equal(byte(), 0);
        for (let i = 2; i < tokens; i++) assert(byte() <= 23);
        floats(tokens * 44);
        ids(tokens * 6);
        for (let i = 0; i < tokens * 6; i++) assert(byte() < 8);
        const events = count(256);
        const sources = Array.from({ length: events }, i32);
        const targets = Array.from({ length: events }, i32);
        const history = [];
        let seenAction = false;
        for (let i = 0; i < events; i++) {
            const type = byte(), own = byte();
            const target = byte(), step = byte(), eventTurn = byte();
            assert(type > 0 && type <= 15 && own <= 1 && target <= 6 && step <= 15 && eventTurn <= 63);
            if (type === 12) assert(!seenAction && eventTurn === 0);
            else seenAction = true;
            history.push({ type, own, target, step, eventTurn, source: sources[i], card: targets[i] });
        }
        for (const ev of history) ev.delta = Array.from({ length: 6 }, float);
        if (live) liveRows.push({ dense, history });
        return { tokens, events, turn, dense, history };
    }

    const op = byte();
    if (op === 0) {
        assert.deepEqual(JSON.parse(body.subarray(offset)), { op: 'vocab', slot });
        seen.vocab++;
        return Buffer.concat([Buffer.of(0), Buffer.from(JSON.stringify({
            vocab: live ? { '<UNK>': 0, GAME_005: 1, CS2_056: 2, HERO_08: 3 } : { '<UNK>': 0, GAME_005: 1 },
            ...(live ? { has_delta_head: true } : {}),
            arch_version: 3, dense_dim: 128, tok_attr_dim: 44, max_comp: 6,
        }))]);
    }
    assert.equal(byte(), slot);
    const header = i16();
    function stepRow() {
        const { tokens } = state();
        const n = count(4096);
        const result = Buffer.alloc(8 + n * 4);
        result.writeInt32LE(n, 4);
        for (let i = 0; i < n; i++) {
            const type = i16(), source = i16(), target = i16(), position = i16(), chooseOne = i16();
            assert(type >= 0 && type <= 10 && source >= -1 && source <= tokens && target >= -1 && target <= tokens);
            assert(position >= -1 && position <= 7 && chooseOne >= -1 && chooseOne <= 3);
            const logit = live ? (type === 0 ? 10 : -10) : type === 5 ? 0 : type === 0 ? 1 : 0.5;
            result.writeFloatLE(logit, 8 + i * 4);
        }
        ids(n * 2);
        for (let i = 0; i < n * 4; i++) assert([0, 1].includes(float()));
        return result;
    }
    if (op === 1) {
        assert.equal(header, 0);
        const result = stepRow();
        assert.equal(offset, body.length);
        if (!live && seen.retries === 0) {
            seen.retries++;
            return null;
        }
        seen.step++;
        return Buffer.concat([Buffer.of(0), result]);
    }
    if (op === 3) {
        assert(header > 0);
        const prefix = Buffer.alloc(5);
        prefix.writeInt32LE(header, 1);
        const rows = Array.from({ length: header }, stepRow);
        assert.equal(offset, body.length);
        seen.steps++;
        seen.maxStepBatch = Math.max(seen.maxStepBatch, header);
        return Buffer.concat([prefix, ...rows]);
    }
    if (op === 4) {
        assert(live && header > 0);
        liveDeltaRoots.push(state());
        for (let i = 0; i < header; i++) state();
        assert.equal(offset, body.length);
        const result = Buffer.alloc(1 + 2 * header * 4);
        result[0] = 4;
        return result;
    }
    assert.equal(op, 2);
    assert(header > 0);
    const first = state();
    for (let i = 1; i < header; i++) state();
    assert.equal(offset, body.length);
    if (first.turn === 0) {
        assert.equal(first.events, 0);
        assert(header >= 32);
        seen.mulligan++;
    } else {
        assert(first.events > 0);
        seen.batch++;
        if (header > 1) seen.multipleEndpoints++;
        if (header === 1) seen.singleEndpoints++;
    }
    const result = Buffer.alloc(5 + header * 4);
    result.writeInt32LE(header, 1);
    return result;
}

const server = net.createServer((socket) => {
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
    socket.on('error', () => {});
    let pending = Buffer.alloc(0);
    socket.on('data', (chunk) => {
        try {
            pending = Buffer.concat([pending, chunk]);
            while (pending.length >= 4) {
                const size = pending.readUInt32BE();
                assert(size > 0 && size <= 64 * 1024 * 1024);
                if (pending.length < 4 + size) break;
                const reply = decode(pending.subarray(4, 4 + size));
                pending = pending.subarray(4 + size);
                if (reply === null) return socket.destroy();
                const prefix = Buffer.alloc(4);
                prefix.writeUInt32BE(reply.length);
                socket.write(prefix);
                socket.write(reply);
            }
        } catch (error) {
            failure = error;
            socket.destroy();
        }
    });
});

async function verifyLiveAdvisor(model) {
    const initial = {
        type: 'advise', matchId: 10, turn: 7, isOwnTurn: true, ownCardsPlayedThisTurn: 2,
        ownHero: { entityId: 100, class: 'WARLOCK', baseMana: 8, heroPowerEntityId: 101, heroPowerExhausted: true },
        enemyHero: { entityId: 200, class: 'MAGE', baseMana: 6, usedMana: 4 },
        ownHand: [{ entityId: 301, cardId: 'CS2_182', cost: 4 }, { entityId: 302, cardId: 'CS2_182', cost: 4 }],
        ownBoard: [{ entityId: 401, cardId: 'CS2_182', attack: 4, health: 5, exhausted: true }],
        enemyHandCount: 3, enemyDeckCount: 17,
        temporal12: [.1, .2, .3, .4, .5, 1, 1, 1, 1, 1, 1, .7],
        historyEvents: [
            { turn: 6, turnStep: 1, eventType: 1, isOwn: false, sourceCardId: 'TOY_COIN3' },
            { turn: 7, turnStep: 7, eventType: 4, isOwn: true, sourceCardId: ' HERO_07ebp ',
                targetCardId: 'HERO_08a', targetSide: 2, delta6: [60, -60, 0, 0] },
        ],
    };
    const near = (actual, expected) => assert(Math.abs(actual - expected) < 1e-5, '' + actual + ' != ' + expected);

    async function withAdvisor(args, test) {
        const child = spawn(dotnet, [dll, 'autostone-advisor-serve', model, 'lethal_ms=0', 'eot_eval=delta',
            'rollout_k=4', 'gumbel_m=1', 'rollout_temp=0', ...args], { cwd, stdio: ['pipe', 'pipe', 'inherit'] });
        const closed = once(child, 'close');
        const lines = readline.createInterface({ input: child.stdout })[Symbol.asyncIterator]();
        const read = async () => {
            const { value, done } = await lines.next();
            if (failure) throw failure;
            assert(!done, 'Advisor exited before responding');
            return JSON.parse(value);
        };
        const ask = async request => {
            child.stdin.write(JSON.stringify(request) + '\n');
            const response = await read();
            assert(response.ok, JSON.stringify(response));
            return response;
        };
        const timeout = setTimeout(() => child.kill(), 60000);
        try {
            assert.equal((await read()).status, 'ready');
            await test(ask);
        } finally {
            clearTimeout(timeout);
            child.stdin.end();
            const [code] = await closed;
            assert.equal(code, 0);
        }
    }

    function afterFirst(request, response) {
        assert.equal(response.planReused, false);
        assert.equal(response.line[0].type, 'PLAY_CARD');
        assert.equal(response.line[1]?.type, 'PLAY_CARD', JSON.stringify(response));
        const { sourceEntityId, position } = response.line[0];
        const next = structuredClone(request);
        next.ownHero.usedMana = 4;
        next.ownCardsPlayedThisTurn = 3;
        next.ownHand = request.ownHand.filter(c => c.entityId !== sourceEntityId);
        assert.equal(next.ownHand.length, 1);
        next.ownBoard.splice(position, 0, {
            entityId: sourceEntityId, cardId: 'CS2_182', attack: 4, health: 5, exhausted: true, numTurnsInPlay: 0,
        });
        next.historyEvents.push({ turn: 7, turnStep: 8, eventType: 1, isOwn: true, sourceCardId: 'CS2_182' });
        return next;
    }

    await withAdvisor([], async ask => {
        let cursor = liveRows.length;
        const deltaCursor = liveDeltaRoots.length;
        const first = await ask(initial);
        const root = liveRows[cursor];
        near(root.dense[100], .4);
        near(root.dense[107], .7);
        assert.deepEqual(root.history, [
            { type: 1, own: 0, target: 0, step: 1, eventTurn: 6, source: 1, card: 0, delta: [0, 0, 0, 0, 0, 0] },
            { type: 4, own: 1, target: 2, step: 7, eventTurn: 7, source: 2, card: 3, delta: [50, -50, 0, 0, 0, 0] },
        ]);
        const deltaRoots = liveDeltaRoots.slice(deltaCursor);
        assert(deltaRoots.length > 0, 'Expected a delta RPC during the initial search');
        for (const deltaRoot of deltaRoots) {
            assert.deepEqual(deltaRoot.history, root.history);
            near(deltaRoot.dense[100], .4);
            near(deltaRoot.dense[107], .7);
        }
        const simulated = liveRows.slice(cursor + 1).find(row => row.history.length === 3);
        assert(simulated, 'Expected a simulation with one appended event');
        near(simulated.dense[100], .6);
        near(simulated.dense[107], .8);
        for (const i of [0, 1, 2, 3, 4, 11]) near(simulated.dense[84 + i], initial.temporal12[i]);
        near(simulated.dense[89], 0);
        near(simulated.dense[91], 4 / 15);
        near(simulated.dense[93], .2);
        near(simulated.dense[94], 0);

        const next = afterFirst(initial, first);
        cursor = liveRows.length;
        const second = await ask(next);
        assert.equal(second.planReused, true, JSON.stringify(second));
        assert.equal(second.line[0].sourceEntityId, next.ownHand[0].entityId);
        assert.equal(second.nodes, 0);
        assert.equal(liveRows.length, cursor, 'Reuse should bypass evaluation and search');

        for (const mutate of [
            next => { next.ownHand[0].cost = 3; },
            next => { next.ownBoard[0].damage = 1; },
            next => { next.ownHand[0].entityId = 303; },
            next => { next.ownHand.push({ entityId: 304, cardId: 'CS2_182', cost: 4 }); },
            next => { next.matchId += 1; },
        ]) {
            const bad = afterFirst(initial, await ask(initial));
            mutate(bad);
            cursor = liveRows.length;
            assert.equal((await ask(bad)).planReused, false);
            assert(liveRows.length > cursor);
        }

        const stale = afterFirst(initial, await ask(initial));
        cursor = liveRows.length;
        await ask({ ...stale, matchId: 99, type: 'winrate' });
        near(liveRows[cursor].dense[100], .6);
        assert.equal(liveRows[cursor].history.length, 3);
        assert.equal((await ask(stale)).planReused, false);

        const choiceOptions = [{ entityId: 900, cardId: 'CS2_182', cost: 4 },
            { entityId: 901, cardId: 'GAME_005', cost: 0 }];
        cursor = liveRows.length;
        await ask({ ...initial, type: 'choose', pendingChoice: true, choiceOptions });
        assert(liveRows.length > cursor);
        near(liveRows[cursor].dense[100], .4);
        assert.equal(liveRows[cursor].history.length, 2);
    });
    await withAdvisor(['plan_reuse=0'], async ask => {
        const next = afterFirst(initial, await ask(initial));
        assert.equal((await ask(next)).planReused, false);
    });
    console.log('Live advisor history, card counts, temporal features, reuse, and invalidation passed.');
}

async function run() {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'autostone-'));
    const out = path.join(dir, 'rollout.jsonl');
    const duelOut = path.join(dir, 'duel.jsonl');
    const v6Out = path.join(dir, 'v6.jsonl');
    try {
        server.listen(0, '127.0.0.1');
        await once(server, 'listening');
        if (live) {
            await verifyLiveAdvisor('model=gpu:127.0.0.1:' + server.address().port + '/0');
            return;
        }
        const model = `model=gpu:127.0.0.1:${server.address().port}/${slot}`;
        const unistone = 'runs/v63-unistone-g4/unistone-s0.json';
        async function play(cmd, args) {
            const child = spawn(dotnet, [dll, cmd, model, 'first=6800000', 'seeds=1', 'workers=2', ...args],
                { cwd, stdio: 'inherit' });
            const [code] = await once(child, 'exit');
            if (failure) throw failure;
            assert.equal(code, 0);
        }
        await play('autostone-rollout', ['group_k=2', 'rollout_k=2', 'reply_w=1', 'search_mode=legacy',
            'include_privileged=0', `pbrs_unistone=${unistone}`, `out=${out}`]);
        assert.equal(seen.vocab, 1);
        assert(seen.step > 0 && seen.mulligan > 0 && seen.batch > 0 &&
            seen.multipleEndpoints > 0 && seen.singleEndpoints > 0, JSON.stringify(seen));
        const games = fs.readFileSync(out, 'utf8').trim().split(/\r?\n/).map(JSON.parse);
        assert.equal(games.length, 4);
        for (const seat of [1, 2]) {
            const [a, b] = games.filter(g => g.Seat === seat).sort((l, r) => l.GroupId - r.GroupId);
            assert.deepEqual([a.GroupId, b.GroupId], [0, 1]);
            assert.deepEqual([a.Seed, a.Primary, a.Opponent, a.Turn0Samples], [b.Seed, b.Primary, b.Opponent, b.Turn0Samples]);
            for (const game of [a, b]) {
                assert(game.Steps.some(s => s.Actions[s.ChosenIdx].ActionType === 5 && Number.isFinite(s.PbrsEotValue)));
                for (const step of game.Steps) {
                    assert(step.Turn > 0 && !('OppHandIds' in step) && !('OppDeckCounts' in step));
                    const event = game[`EventsSeat${step.Seat}`][step.EventCursor];
                    assert(event.IsOwn && event.Turn === step.Turn);
                    assert.equal(event.EventType, step.Actions[step.ChosenIdx].ActionType + 1);
                }
            }
        }
        await play('autostone-rollout', ['rollout_k=8', 'search_mode=gumbel', 'gumbel_m=4', 'lethal_k=0', `out=${out}`]);
        const searched = fs.readFileSync(out, 'utf8').trim().split(/\r?\n/).map(JSON.parse).flatMap(g => g.Steps)
            .filter(s => s.SearchQ);
        assert(seen.steps > 0 && seen.maxStepBatch > 1 && searched.length > 0, JSON.stringify(seen));
        for (const step of searched) {
            assert.equal(step.SearchQ.length, step.Actions.length);
            assert.equal(step.SearchVisits.length, step.Actions.length);
            assert(step.SearchQ.every(Number.isFinite) && Number.isFinite(step.RootValueLogit));
            assert.equal(step.OldLogProb, 0);
        }
        console.log(JSON.stringify({ ...seen, games: games.length }));
        if (extra.includes('--opponents')) {
            await play('autostone-rollout', ['opp_model=v6fast', `opp_unistone=${unistone}`, `out=${v6Out}`]);
            await play('autostone-duel', [`out=${duelOut}`]);
            for (const file of [v6Out, duelOut]) {
                const games = fs.readFileSync(file, 'utf8').trim().split(/\r?\n/).map(JSON.parse);
                assert.deepEqual(games.map(g => g.Seat).sort(), [1, 2]);
                assert(games.every(g => g.Winner >= 0));
            }
            assert.equal(seen.vocab, 4);
        }
    } finally {
        for (const socket of sockets) socket.destroy();
        server.close();
        for (const file of [out, duelOut, v6Out])
            if (fs.existsSync(file)) fs.unlinkSync(file);
        fs.rmdirSync(dir);
    }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
