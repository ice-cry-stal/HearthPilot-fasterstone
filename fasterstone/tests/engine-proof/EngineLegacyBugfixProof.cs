using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using static Core2026Proof;

// Regression tests for three inherited SabberStone rule bugs reported upstream:
// Overload could lock more crystals than the player owns, a delayed weapon removal
// targeted the hero instead of the marked weapon, and Weapon.HasDeathrattle ignored
// the entity tag set by dynamic deathrattle effects.
internal static class EngineLegacyBugfixProof
{
    private static void Verify(bool condition, string message) => Core2026Proof.Check(condition, message);

    [GroupProof("engine-legacy-bugfixes")]
    internal static void Run()
    {
        var failures = new List<string>();
        foreach (var test in new Action[] { OverloadLockedCappedAtCrystals, PendingWeaponRemovalTargetsMarkedWeapon, DynamicWeaponDeathrattleUsesTag })
            try { test(); } catch (Exception e) { failures.Add(test.Method.Name + ": " + e.Message); }
        Verify(failures.Count == 0, string.Join("; ", failures));
        Console.WriteLine("PASS legacy engine bugfixes: overload cap; delayed weapon removal identity; weapon deathrattle tag");
    }

    private static void OverloadLockedCappedAtCrystals()
    {
        var g = HistoryFactsProof.Fixture();
        var p = g.Player1;
        p[GameTag.MAXRESOURCES] = 10;
        p.BaseMana = 2;
        p.OverloadOwed = 4;
        g.CurrentPlayer = p;
        g.MainRessources();
        Verify(p.BaseMana == 3 && p.OverloadOwed == 0, $"turn start should add one crystal and clear owed Overload, got base {p.BaseMana} owed {p.OverloadOwed}");
        Verify(p.OverloadLocked == 3 && p.RemainingMana == 0, $"Overload locks at most the crystals owned, got locked {p.OverloadLocked} remaining {p.RemainingMana}");
    }

    private static void PendingWeaponRemovalTargetsMarkedWeapon()
    {
        var g = HistoryFactsProof.Fixture();
        var p = g.Player1;
        var oldWeapon = (Weapon)Entity.FromCard(p, Cards.FromId("CS2_106"));
        p.Hero.AddWeapon(oldWeapon);
        oldWeapon.ToBeDestroyed = true;
        var newWeapon = (Weapon)Entity.FromCard(p, Cards.FromId("CS2_106"));
        p.Hero.AddWeapon(newWeapon);
        g.DeathProcessingAndAuraUpdate();
        Verify(p.Hero.Weapon == newWeapon, "pending destruction of the replaced weapon removed the new weapon");

        var direct = HistoryFactsProof.Fixture();
        var q = direct.Player1;
        var weapon = (Weapon)Entity.FromCard(q, Cards.FromId("CS2_106"));
        q.Hero.AddWeapon(weapon);
        weapon.ToBeDestroyed = true;
        direct.DeathProcessingAndAuraUpdate();
        Verify(q.Hero.Weapon == null, "pending destruction did not remove the marked equipped weapon");
    }

    private static void DynamicWeaponDeathrattleUsesTag()
    {
        var g = HistoryFactsProof.Fixture();
        var p = g.Player1;
        var weapon = (Weapon)Entity.FromCard(p, Cards.FromId("CS2_106"));
        Verify(!weapon.HasDeathrattle, "plain weapon starts without Deathrattle");
        weapon.HasDeathrattle = true;
        Verify(weapon.HasDeathrattle, "weapon Deathrattle setter is not visible to getter");

        var native = (Weapon)Entity.FromCard(p, Cards.FromId("FP1_021"));
        Verify(native.HasDeathrattle, "Death's Bite starts with its printed Deathrattle");
        native.HasDeathrattle = false;
        Verify(!native.HasDeathrattle, "weapon Deathrattle tag override does not suppress the printed keyword");
    }
}
