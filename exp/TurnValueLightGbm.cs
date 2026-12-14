using System.Diagnostics;
using System.Text.Json;

internal static partial class TurnValueExperiment
{
    public static int SampleShard(string[] args)
    {
        if (args.Length != 5 || !int.TryParse(args[0], out int seed) || seed is < 0 or > 10_000_000
            || !int.TryParse(args[1], out int count) || count is < 1 or > 1000)
        {
            Console.Error.WriteLine("Usage: Experiment turn-value-sample <first-seed> <games> <deck-list> <coach-run> <output.jsonl>");
            return 2;
        }
        var meta = ExperimentMeta.Load("black-empire");
        var decks = ReadDecks(args[2], meta);
        var stats = new Counters();
        var elapsed = Stopwatch.StartNew();
        var scenes = Collect(seed, count, decks[0], decks, meta, stats, LoadCoaches(args[3]), "sample",
            opening: true, simulateKnownEffects: true);
        string output = Path.GetFullPath(args[4]);
        Directory.CreateDirectory(Path.GetDirectoryName(output));
        using (var rows = File.CreateText(output + ".tmp"))
            foreach (var scene in scenes) rows.WriteLine(JsonSerializer.Serialize(scene));
        File.Move(output + ".tmp", output, overwrite: true);
        var report = new
        {
            FirstSeed = seed, GameCount = count, Samples = Describe(scenes), DecisionPolicy,
            Meta = meta.Id, Manifest = meta.Manifest.Hash, VisibleEffects = true,
            stats.FailedWorlds, stats.SkippedRoots, ElapsedSeconds = elapsed.Elapsed.TotalSeconds
        };
        File.WriteAllText(output + ".report.json", JsonSerializer.Serialize(report, Json));
        return 0;
    }

    public static int EvaluateLightGbm(string[] args)
    {
        if (args.Length != 6 || !int.TryParse(args[0], out int seeds) || seeds is < 1 or > 1000)
        {
            Console.Error.WriteLine("Usage: Experiment turn-value-lightgbm-eval <seeds> <deck-list> <coach-run> <mlp-run> <data-dir> <model-dir>");
            return 2;
        }
        var meta = ExperimentMeta.Load("black-empire");
        var decks = ReadDecks(args[1], meta);
        var coaches = LoadCoaches(args[2]);
        var mlp = JsonSerializer.Deserialize<TurnValueModel>(File.ReadAllText(Path.Combine(args[3], "model.json")));
        var heldOut = Directory.GetFiles(args[4], "test-*.jsonl").Order(StringComparer.Ordinal)
            .SelectMany(File.ReadLines).Select(line => JsonSerializer.Deserialize<Scene>(line)).ToList();
        using var export = JsonDocument.Parse(File.ReadAllText(Path.Combine(args[5], "lightgbm-engine.json")));
        var learned = export.RootElement.GetProperty("Model").Deserialize<TreeValueModel>();
        var reference = export.RootElement.GetProperty("ReferencePredictions").Deserialize<double[]>();
        var features = heldOut.SelectMany(scene => scene.Routes).SelectMany(route => route).Select(row => row.Features).ToArray();
        if (features.Length != reference.Length || features.Length == 0)
            throw new InvalidDataException("LightGBM export does not match the held-out rows.");
        double maxError = features.Select((row, index) => Math.Abs(learned.Predict(row) - reference[index])).Max();
        if (maxError > 1e-10) throw new InvalidDataException($"LightGBM inference mismatch: {maxError}.");

        (string Label, ITurnValueModel Model)[] policies = [("rules", null), ("mlp", mlp), ("lightgbm", learned)];
        var results = new List<Duel>();
        var stats = new Counters();
        for (int i = 0; i < seeds; i++)
        {
            int seed = 8_000_000 + i;
            var opponent = decks[i % decks.Length];
            foreach (int seat in new[] { 1, 2 })
            foreach (var (label, model) in policies)
            {
                var match = PlayMatch(decks[0], opponent, seat, seed, meta, model, coaches[opponent.Label], stats,
                    simulateKnownEffects: true);
                results.Add(new Duel(seed, opponent.Label, seat, model != null, true, match.Winner, label,
                    match.OpeningQuestsOffered, match.OpeningQuestsActivated));
            }
            if ((i + 1) % 4 == 0 || i + 1 == seeds) Console.WriteLine($"Evaluation seeds: {i + 1}/{seeds}");
        }
        var report = new
        {
            DecisionPolicy, Format = "FT_STANDARD", Meta = meta.Id, Manifest = meta.Manifest.Hash, VisibleEffects = true,
            HeldOut = Describe(heldOut), MaxPredictionError = maxError,
            Ranking = policies.Where(policy => policy.Model != null)
                .ToDictionary(policy => policy.Label, policy => Score(heldOut, policy.Model)),
            Duels = results.GroupBy(duel => duel.Policy).Select(group => new
            {
                Policy = group.Key, Games = group.Count(), Wins = group.Count(duel => WinValue(duel) == 1),
                Draws = group.Count(duel => duel.Winner == 0)
            }),
            VsMlp = PairedChange(results, "lightgbm", "mlp"), VsRules = PairedChange(results, "lightgbm", "rules"),
            stats.SearchFallbacks, stats.FailedWorlds, Results = results
        };
        File.WriteAllText(Path.Combine(args[5], "evaluation.json"), JsonSerializer.Serialize(report, Json));
        return 0;
    }

    private static Dictionary<string, TurnValueModel> LoadCoaches(string directory) =>
        JsonSerializer.Deserialize<Dictionary<string, TurnValueModel>>(
            File.ReadAllText(Path.Combine(directory, "opponent-models.json")));
}
