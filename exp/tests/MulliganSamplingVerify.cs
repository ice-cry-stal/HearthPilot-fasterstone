using SabberStoneCore.Enums;

internal static partial class TurnValueExperiment
{
    public static int MulliganSamplingVerify()
    {
        const string quest = "TLC_602", sidequest = "END_017", twin = "CS2_182";
        const string unique = "CS2_231", filler = "CS2_168", coin = "GAME_005";
        const int draws = 64;

        static void Check(bool condition, string message)
        {
            if (!condition) throw new InvalidDataException(message);
        }

        static IEnumerable<string> Sorted(IEnumerable<string> ids) => ids.OrderBy(id => id, StringComparer.Ordinal);

        static void CheckDeck(MetaSample sample, string[] deck, int deckSize)
        {
            var remaining = sample.OwnDeck.SelectMany(c => Enumerable.Repeat(c.Id, c.Count)).ToArray();
            Check(remaining.Length == deckSize && sample.Dense64[21] == deckSize / 10.0, "Wrong remaining deck size.");
            Check(Sorted(remaining.Concat(sample.Hand.Select(c => c.Id).Where(id => id != coin)))
                .SequenceEqual(Sorted(deck)), "Hand and deck must account for every original copy.");
        }

        static MetaSample[] Capture(MulliganCard[] offered, bool hasCoin, string[] deck, int masks, int[] expectedKeeps)
        {
            var scalar = new List<MetaSample>();
            MetaSample[] batch = null;
            static float Score(MetaSample sample) => sample.Hand.Count(c => c.Id == twin);
            static double Bonus(string id, bool hasCoin) => -10;

            var scalarKeeps = MetaSearchEnsemble.ChooseMulliganWith(sample =>
            {
                scalar.Add(sample);
                return Score(sample);
            }, offered, hasCoin, deck, CardClass.WARRIOR, CardClass.MAGE, 12345, draws, Bonus);
            var batchKeeps = MetaSearchEnsemble.ChooseMulliganWith(null, offered, hasCoin, deck,
                CardClass.WARRIOR, CardClass.MAGE, 12345, draws, Bonus, samples =>
                {
                    batch = samples;
                    return samples.Select(Score).ToArray();
                });

            Check(scalarKeeps.SequenceEqual(expectedKeeps) && batchKeeps.SequenceEqual(expectedKeeps), "Wrong scalar or batch keep IDs.");
            Check(batch != null && scalar.Count == masks * draws && batch.Length == scalar.Count, "Wrong number of samples.");
            for (int i = 0; i < scalar.Count; i++)
                Check(batch[i].Seat == scalar[i].Seat && batch[i].Hand.SequenceEqual(scalar[i].Hand) &&
                    batch[i].OwnDeck.SequenceEqual(scalar[i].OwnDeck) && batch[i].Dense64.SequenceEqual(scalar[i].Dense64),
                    "Scalar and batch samples differ.");
            return batch;
        }

        MulliganCard[] secondOffers = [new(40, twin, 4), new(11, quest, 1), new(31, unique, 1), new(12, sidequest, 1), new(99, coin, 0)];
        string[] secondDeck = [quest, sidequest, unique, twin, twin, filler, filler];
        var second = Capture(secondOffers, true, secondDeck, masks: 4, expectedKeeps: [11, 12]);
        foreach (var sample in second)
        {
            CheckDeck(sample, secondDeck, 3);
            Check(sample.Seat == 2 && sample.Hand.Length == 5 && sample.Hand.Count(c => c.Id == coin) == 1,
                "Second seat must keep exactly one Coin and take no turn-one draw.");
        }
        var replaceBoth = second.Take(draws).ToArray();
        Check(replaceBoth.All(s => s.Hand.All(c => c.Id != unique)), "A thrown entity was redrawn during replacements.");
        Check(replaceBoth.All(s => s.Hand.Count(c => c.Id == twin) <= 1), "Only the copy already in the deck is eligible for replacement.");
        Check(replaceBoth.Any(s => s.Hand.Any(c => c.Id == twin) && s.OwnDeck.Any(c => c.Id == twin && c.Count == 1)),
            "A separate copy of a thrown card must remain eligible for replacement.");

        MulliganCard[] firstOffers = [new(3, unique, 1), new(2, quest, 1), new(1, quest, 1)];
        string[] firstDeck = [quest, quest, unique, twin, filler, filler];
        var first = Capture(firstOffers, false, firstDeck, masks: 4, expectedKeeps: [1]);
        foreach (var sample in first)
        {
            CheckDeck(sample, firstDeck, 2);
            Check(sample.Seat == 1 && sample.Hand.Length == 4 && sample.Hand.All(c => c.Id != coin),
                "First seat must take a turn-one draw and receive no Coin.");
        }
        var firstReplaceBoth = first.Take(draws).ToArray();
        Check(firstReplaceBoth.All(s => s.Hand[0].Id == quest && s.Hand.Skip(1).Take(2).All(c => c.Id == twin || c.Id == filler)),
            "Only one copy of a quest is forced, and replacements must exclude thrown entities.");
        Check(firstReplaceBoth.Any(s => s.Hand[^1].Id == unique) && firstReplaceBoth.Any(s => s.Hand[^1].Id == quest) &&
            firstReplaceBoth.Any(s => s.Hand[^1].Id == twin || s.Hand[^1].Id == filler),
            "The first draw must be able to pick either a returned card or an untouched card.");

        var shortDeck = Capture([new(1, unique, 1), new(2, filler, 1)], false, [unique, filler, twin], masks: 4, expectedKeeps: []);
        Check(shortDeck.Take(draws).All(s => s.Hand.Select(c => c.Id).SequenceEqual(new[] { twin, filler, unique }) && s.OwnDeck.Length == 0),
            "With only one replacement available, the unfilled slot stays and the first draw picks the returned card.");

        Console.WriteLine("Mulligan sampling regression passed.");
        return 0;
    }
}
