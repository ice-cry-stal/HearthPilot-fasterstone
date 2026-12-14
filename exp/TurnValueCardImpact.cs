extern alias simulator;

using System.Diagnostics;
using System.Text.Json;
using SabberStoneCore.Actions;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;
using Simulation = simulator::HsSim.Simulation;

internal static partial class TurnValueExperiment
{
    private const string Xavius = "EDR_856", Archaedas = "BE_055", Hammer = "BE_055t";
    private sealed record EffectSelection(string Source, string Effect, string EffectName, string Selected,
        int Turn, int Step, Game WithEffect, Game WithoutEffect);
    private sealed record EffectPair(int Seed, int Seat, string Opponent, string Source, string Effect,
        string EffectName, string Selected, int Turn, int WithEffect, int WithoutEffect);

    public static int MeasureCardImpact(string[] args)
    {
        bool simulateKnownEffects = args.Length == 6 && args[5] == "--visible-effects";
        if ((args.Length != 5 && !simulateKnownEffects) || !int.TryParse(args[0], out int seeds) || seeds is < 1 or > 1000)
        {
            Console.Error.WriteLine("Usage: Experiment turn-value-card-impact <seeds> <model-run> <coach-run> <deck-list> <output-dir> [--visible-effects]");
            return 2;
        }

        var elapsed = Stopwatch.StartNew();
        var meta = ExperimentMeta.Load("black-empire");
        var decks = ReadDecks(args[3], meta);
        var primary = decks[0];
        var model = JsonSerializer.Deserialize<TurnValueModel>(File.ReadAllText(Path.Combine(args[1], "model.json")));
        var coaches = JsonSerializer.Deserialize<Dictionary<string, TurnValueModel>>(
            File.ReadAllText(Path.Combine(args[2], "opponent-models.json")));
        var stats = new Counters();
        var pairs = new List<EffectPair>();
        int chosenGifts = 0, chosenHammers = 0, missedEffects = 0;
        for (int i = 0; i < seeds; i++)
        {
            int seed = 4_000_000 + i;
            var opponent = decks[i % decks.Length];
            var coach = coaches[opponent.Label];
            foreach (int seat in new[] { 1, 2 })
            {
                var selections = new Dictionary<string, EffectSelection>(StringComparer.Ordinal);
                PlayMatch(primary, opponent, seat, seed, meta, model, coach, stats, observeAction: (game, task, step) =>
                {
                    if (task.Controller.PlayerId != seat || task is not ChooseTask { Choices.Count: 1 } choice
                        || task.Controller.Choice == null || !game.Resolution.HasSuspendedEffect) return;
                    int sourceId = DarkGifts.RecipeSource(game, task.Controller.Choice.SourceId);
                    if (!game.IdEntityDic.TryGetValue(sourceId, out var actor)) return;
                    string sourceCard = actor.Card.Id;
                    if (sourceCard is not (Xavius or Archaedas) || selections.ContainsKey(sourceCard)) return;

                    var selection = IsolateEffect(game, choice, sourceCard, step);
                    if (selection == null) { missedEffects++; return; }
                    selections.Add(sourceCard, selection);
                    if (sourceCard == Xavius) chosenGifts++; else chosenHammers++;
                }, simulateKnownEffects: simulateKnownEffects);
                foreach (var selection in selections.Values)
                {
                    var positive = PlayMatch(primary, opponent, seat, seed, meta, model, coach,
                        stats, selection.WithEffect, selection.Step + 1, simulateKnownEffects: simulateKnownEffects);
                    var negative = PlayMatch(primary, opponent, seat, seed, meta, model, coach,
                        stats, selection.WithoutEffect, selection.Step + 1, simulateKnownEffects: simulateKnownEffects);
                    pairs.Add(new EffectPair(seed, seat, opponent.Label, selection.Source, selection.Effect,
                        selection.EffectName, selection.Selected, selection.Turn, positive.Winner, negative.Winner));
                }
            }
            if ((i + 1) % 4 == 0 || i + 1 == seeds)
                Console.WriteLine($"{2 * (i + 1)}/{2 * seeds} games; Xavius={chosenGifts}; Archaedas={chosenHammers}");
        }

        var report = new
        {
            Format = "FT_STANDARD", Meta = meta.Id, Manifest = meta.Manifest.Hash, DecisionPolicy,
            BaselineGames = 2 * seeds, Seeds = seeds, PrimaryDeck = primary.Label, VisibleEffects = simulateKnownEffects,
            Opponents = decks.Select(deck => deck.Label).ToArray(), SkippedEffectChoices = missedEffects,
            Effects = pairs.GroupBy(pair => pair.Source).Select(group => new
            {
                Source = group.Key, Overall = DescribeEffect(group),
                ByEffect = group.GroupBy(pair => pair.Effect).Select(effect => new
                {
                    Effect = effect.Key, Name = effect.First().EffectName, Result = DescribeEffect(effect)
                }).ToArray()
            }).ToArray(),
            Pairs = pairs, stats.SearchFallbacks, stats.FailedWorlds, ElapsedSeconds = elapsed.Elapsed.TotalSeconds
        };
        Directory.CreateDirectory(args[4]);
        File.WriteAllText(Path.Combine(args[4], "report.json"), JsonSerializer.Serialize(report, Json));
        return 0;
    }

    private static EffectSelection IsolateEffect(Game game, ChooseTask choice, string sourceCard, int step)
    {
        int id = choice.Choices.Single();
        var selected = game.IdEntityDic[id];
        int seat = choice.Controller.PlayerId;
        var baseline = game.CloneExact(history: true);
        var ablation = game.CloneExact(history: true);
        if (sourceCard == Xavius)
        {
            int link = selected[GameTag.DARK_GIFT_ENTITY];
            if (link == 0) return null;
            var gift = game.IdEntityDic[link].Card;
            ablation.IdEntityDic[id][GameTag.DARK_GIFT_ENTITY] = 0;
            Choose(baseline, seat, id);
            Choose(ablation, seat, id);
            var normal = baseline.IdEntityDic[id];
            var muted = ablation.IdEntityDic[id];
            // Sweet Dreams changes where the chosen minion ends up, so check engine state after the choice.
            if (normal.Zone.Type == muted.Zone.Type
                && DarkGifts.GiftsOf(normal).Select(g => g.Card.Id).SequenceEqual(DarkGifts.GiftsOf(muted).Select(g => g.Card.Id)))
                return null;
            return new EffectSelection(sourceCard, gift.Id, gift.Name, selected.Card.Id, game.Turn, step, baseline, ablation);
        }

        Choose(baseline, seat, id);
        Choose(ablation, seat, id);
        var weapon = baseline.IdEntityDic[id];
        var mutedWeapon = ablation.IdEntityDic[id];
        if (weapon.Card.Id != Hammer || weapon.Zone != Seat(baseline, seat).HandZone) return null;
        int spell = PayloadRules.WeaponSpellDbfId(weapon);
        if (spell == 0) return null;
        var definition = Cards.FromAssetId(spell);
        PayloadRules.Clear(mutedWeapon, PayloadPolicy.Silence);
        if (PayloadRules.WeaponSpellDbfId(mutedWeapon) != 0 || mutedWeapon.Card.Id != Hammer
            || mutedWeapon.Cost != weapon.Cost)
            throw new InvalidOperationException("Hammer ablation must preserve the weapon and its mana cost.");
        return new EffectSelection(sourceCard, definition.Id, definition.Name, Hammer, game.Turn, step, baseline, ablation);
    }

    private static void Choose(Game game, int seat, int id)
    {
        var task = Simulation.Legal(game).OfType<ChooseTask>()
            .Single(choice => choice.Controller.PlayerId == seat && choice.Choices.SequenceEqual([id]));
        Apply(game, task);
    }

    private static object DescribeEffect(IEnumerable<EffectPair> samples)
    {
        var pairs = samples.ToArray();
        int normalWins = pairs.Count(pair => pair.WithEffect == pair.Seat);
        int mutedWins = pairs.Count(pair => pair.WithoutEffect == pair.Seat);
        return new
        {
            Games = pairs.Length, WithWins = normalWins, WithoutWins = mutedWins,
            WinBeforeLossAfter = pairs.Count(pair => pair.WithEffect == pair.Seat && pair.WithoutEffect != 0 && pair.WithoutEffect != pair.Seat),
            LossBeforeWinAfter = pairs.Count(pair => pair.WithoutEffect == pair.Seat && pair.WithEffect != 0 && pair.WithEffect != pair.Seat),
            Difference = (normalWins - mutedWins) / (double)pairs.Length,
            WithDraws = pairs.Count(pair => pair.WithEffect == 0),
            WithoutDraws = pairs.Count(pair => pair.WithoutEffect == 0)
        };
    }
}
