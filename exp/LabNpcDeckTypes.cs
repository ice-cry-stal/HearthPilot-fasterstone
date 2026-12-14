// Trimmed copy of SoloStone plugin/Npc/World/NpcDeckLibrary.cs data types (lines 1-76) for AutoDeckPlan in the lab;
// the library loader itself needs the NPC world runtime and is left out.
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;

// WP1 (any-deck brain). data/npc/decks-v1.json: every admitted NPC deck, its tags and optional hand-written plan.
public enum DeckArchetype { Aggro, Tempo, Midrange, Control, Combo }

// League order matches LadderRules star indices: Bronze 0-29 ... Diamond 120-149, Legend 150.
public enum LadderBand { Bronze, Silver, Gold, Platinum, Diamond, Legend }

public sealed class NpcDeckCard
{
    public string Id { get; }
    public int Count { get; }
    public NpcDeckCard(string id, int count) { Id = id; Count = count; }
}

public sealed class NpcDeckSideboard
{
    public string Owner { get; }
    public IReadOnlyList<NpcDeckCard> Cards { get; }
    public NpcDeckSideboard(string owner, IEnumerable<NpcDeckCard> cards) { Owner = owner; Cards = GoldenData.Copy(cards); }
}

public sealed class NpcDeckTags
{
    public DeckArchetype Archetype { get; }
    public int PowerTier { get; }        // 1 = top meta ... 5 = meme
    public int PilotDifficulty { get; }  // 1 = easy to pilot ... 5 = hard (measured by admission pilotability)
    public int Annoyance { get; }        // 0-3: mill, OTK, removal spam, heavy burn
    public int Fun { get; }              // 1-5, owner/playtest judged
    public LadderBand MinBand { get; }
    public LadderBand MaxBand { get; }
    public NpcDeckTags(DeckArchetype archetype, int powerTier, int pilotDifficulty, int annoyance, int fun,
        LadderBand minBand, LadderBand maxBand)
    { Archetype = archetype; PowerTier = powerTier; PilotDifficulty = pilotDifficulty; Annoyance = annoyance; Fun = fun;
      MinBand = minBand; MaxBand = maxBand; }
    public bool Allows(LadderBand band) => band >= MinBand && band <= MaxBand;
}

public sealed class NpcDeckSource
{
    public string Site { get; }
    public string Url { get; }
    public string Accessed { get; }
    public string DeckCode { get; }
    public string Changes { get; }
    public NpcDeckSource(string site, string url, string accessed, string deckCode, string changes)
    { Site = site; Url = url; Accessed = accessed; DeckCode = deckCode; Changes = changes; }
}

public sealed class NpcDeckEntry
{
    public string Id { get; }               // library id, e.g. "npc-dragon-warrior"; doubles as LocalDeck id
    public int Version { get; }
    public string Name { get; }
    public string Class { get; }            // CardClass name, e.g. "WARRIOR"
    public string Hero { get; }             // base hero card id, e.g. "HERO_01"
    public string Origin { get; }           // "golden" | "recipe:<id>" | "candidate:<id>" | "batch-3:<id>" | "casual-curated"
    public string Admission { get; }        // "admitted" | "casual" | "rejected" (from admission-report-v1.json) | "core" (NpcCoreDecks)
    public string PlanId { get; }           // optional hand-written overlay id (DeckPlans.ForId); null = AutoDeckPlan only
    public NpcDeckTags Tags { get; }
    public NpcDeckSource Source { get; }
    public IReadOnlyList<NpcDeckCard> Cards { get; }
    public IReadOnlyList<NpcDeckSideboard> Sideboards { get; }
    public NpcDeckEntry(string id, int version, string name, string cardClass, string hero, string origin, string admission,
        string planId, NpcDeckTags tags, NpcDeckSource source, IEnumerable<NpcDeckCard> cards, IEnumerable<NpcDeckSideboard> sideboards)
    { Id = id; Version = version; Name = name; Class = cardClass; Hero = hero; Origin = origin; Admission = admission;
      PlanId = planId; Tags = tags; Source = source; Cards = GoldenData.Copy(cards); Sideboards = GoldenData.Copy(sideboards); }
    public bool Admitted => Admission == "admitted";
    // Plan id the pilot resolves through DeckPlans.ForId: hand-written overlay if present, else the derived plan.
    public string EffectivePlanId => PlanId ?? AutoDeckPlan.PlanIdFor(Id);
    public IEnumerable<string> ExpandedCardIds() => Cards.SelectMany(card => Enumerable.Repeat(card.Id, card.Count));
}


public static class LabDeckStyles
{
    public static DeckStyle StyleFor(DeckArchetype archetype) => archetype switch
    {
        DeckArchetype.Aggro or DeckArchetype.Tempo => DeckStyle.Tempo, DeckArchetype.Control => DeckStyle.Control,
        DeckArchetype.Combo => DeckStyle.Combo, _ => DeckStyle.Value
    };
}
