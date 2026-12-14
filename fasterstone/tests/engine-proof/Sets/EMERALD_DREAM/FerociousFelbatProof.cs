using SabberStoneCore.Model.Entities;
using static Core2026Proof;
using static StandardSetsProof;

internal static class FerociousFelbatProof
{
    internal static void Run() => StandardSetsProof.Case("EDR_892", (g, p, id) =>
    {
        RavenousFelhunterProof.Resurrection(g, id, true);

        var dead = Summon(p, "EDR_110");
        dead.Silence();
        Kill(g, dead);
        p.SetasideZone.Add(p.GraveyardZone.Remove(dead));
        var felbat = (Minion)Play(g, p, id);
        Kill(g, felbat);
        Core2026Proof.Check(p.BoardZone.Count(m => m.Card.Id == "EDR_110") == 2,
            "recorded death remains eligible after the corpse leaves the graveyard");
    });
}
