using SabberStoneCore.Actions;
using SabberStoneCore.Config;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;

internal sealed record ImportedDeck(string Label, string Name, FormatType Format, Card Hero, Card[] Main,
    IReadOnlyDictionary<string, string[]> Sideboards)
{
    public static ImportedDeck Parse(string label, string input, ExperimentMeta meta)
    {
        string text = input.StartsWith('@') ? File.ReadAllText(input[1..]) : input;
        var code = DeckCodeText.TryDecode(DeckCodeText.FindCode(text, out string name))
            ?? throw new ArgumentException($"{label}: invalid Hearthstone deck code.");
        var format = (FormatType)code.Format;
        if (format is not (FormatType.FT_STANDARD or FormatType.FT_WILD))
            throw new ArgumentException($"{label}: unsupported format {format}. Use a Standard or Wild code.");
        if (code.Cards.Count == 0 || code.Cards.Sum(row => (long)row.qty) > 100
            || code.Sideboards.Sum(row => (long)row.qty) > 100)
            throw new ArgumentException($"{label}: invalid number of cards in the code.");

        var encodedHero = Cards.FromAssetId(code.Hero);
        var heroClass = encodedHero?.Type == CardType.HERO ? encodedHero.Class : code.Hero switch
        {
            64739 => CardClass.WARRIOR, // HERO_01f (Garrosh of Might)
            _ => CardClass.INVALID
        };
        var hero = LocalDecks.PlayerHeroes.Select(Cards.FromId).FirstOrDefault(card => card.Class == heroClass);
        if (hero == null)
            throw new ArgumentException($"{label}: unsupported hero DBF ID {code.Hero}.");

        var byDbf = code.Cards.Select(row => row.dbId)
            .Concat(code.Sideboards.SelectMany(row => new[] { row.dbId, row.owner }))
            .Distinct().ToDictionary(id => id, Cards.FromAssetId);
        var unsupported = byDbf.Where(entry => entry.Value == null || !entry.Value.Implemented)
            .Select(entry => entry.Value == null ? $"DBF {entry.Key}" : $"{entry.Value.Name} ({entry.Value.Id})").ToArray();
        if (unsupported.Length != 0)
            throw new ArgumentException($"{label}: cards unavailable in this SoloStone engine: {string.Join(", ", unsupported)}.");

        var ids = code.Cards.SelectMany(row => Enumerable.Repeat(byDbf[row.dbId].Id, row.qty)).ToList();
        foreach (string companion in ids.ToArray().SelectMany(LocalDecks.FabledBundle))
            if (!ids.Contains(companion)) ids.Add(companion);
        var main = ids.Select(Cards.FromId).ToArray();
        var sides = code.Sideboards.GroupBy(row => byDbf[row.owner].Id).Select(group => new LocalSideboard
        {
            Source = group.Key,
            Cards = group.SelectMany(row => Enumerable.Repeat(byDbf[row.dbId].Id, row.qty)).ToList()
        }).ToArray();
        if (format == FormatType.FT_STANDARD)
        {
            var outsideStandard = main.Where(card => !LocalDecks.IsFabledCompanion(card.Id))
                .Concat(sides.SelectMany(row => row.Cards).Select(Cards.FromId))
                .Where(card => !meta.IsStandard(card)).Select(card => $"{card.Name} ({card.Id})").Distinct().ToArray();
            if (outsideStandard.Length != 0)
                throw new ArgumentException($"{label}: outside the {meta.Id} Standard card pool: {string.Join(", ", outsideStandard)}.");
        }
        var illegal = main.Where(card => !LocalDecks.IsFabledCompanion(card.Id)
            && (!card.Collectible || !LocalDecks.IsAllowedInDeck(card, hero.Class))).Select(card => card.Id).Distinct().ToArray();
        if (illegal.Length != 0)
            throw new ArgumentException($"{label}: invalid cards for {hero.Class}: {string.Join(", ", illegal)}.");
        if (!LocalCardCatalog.WithinCopyLimits(ids) || main.GroupBy(card => card.Id)
            .Any(group => group.Count() > (group.First().Rarity == Rarity.LEGENDARY ? 1 : 2)))
            throw new ArgumentException($"{label}: main deck exceeds card copy limits.");

        var sideboards = sides.ToDictionary(row => row.Source, row => row.Cards.ToArray());
        try
        {
            LocalDecks.ValidateRunes(main, hero.Class);
            LocalDecks.ValidateNativeSave(ids, sides, complete: true);
            DeckbuildingRules.Validate(ids, sideboards, format);
        }
        catch (InvalidOperationException error)
        {
            throw new ArgumentException($"{label}: {error.Message}", error);
        }
        return new ImportedDeck(label, string.IsNullOrWhiteSpace(name) ? hero.Class.ToString() : name,
            format, hero, main, sideboards);
    }

    public static Game CreateGame(ImportedDeck first, ImportedDeck second, int seed, ExperimentMeta meta)
    {
        var config = new GameConfig
        {
            Player1Name = first.Name, Player2Name = second.Name,
            Player1HeroClass = first.Hero.Class, Player2HeroClass = second.Hero.Class,
            Player1HeroCard = first.Hero, Player2HeroCard = second.Hero,
            Player1Deck = first.Main.ToList(), Player2Deck = second.Main.ToList(),
            Player1Sideboards = first.Sideboards, Player2Sideboards = second.Sideboards,
            FormatType = first.Format, PoolFormat = GenerationFormat.Standard, EnableCorpses = true,
            StartPlayer = 1, Shuffle = true, RandomSeed = seed, SkipMulligan = false, History = true, Logging = false
        };
        ExperimentMeta.UseManifest(config, meta.Manifest);
        var game = new Game(config);
        game.StartGame();
        return game;
    }
}
