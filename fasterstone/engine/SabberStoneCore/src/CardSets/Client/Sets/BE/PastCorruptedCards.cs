using SabberStoneCore.Model;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class PastCorruptedCards
    {
        [StandardCard("DMF_054e", 66622)]
        [StandardCard("DMF_054t", 62151)]
        [StandardCard("DMF_061t", 61466)]
        [StandardCard("DMF_061t2", 61465)]
        [StandardCard("DMF_064t", 62076)]
        [StandardCard("DMF_073t", 61638)]
        [StandardCard("DMF_078t", 61671)]
        [StandardCard("DMF_080t", 61675)]
        [StandardCard("DMF_082t", 61678)]
        [StandardCard("DMF_083t", 61688)]
        [StandardCard("DMF_090e", 61938)]
        [StandardCard("DMF_090t", 61848)]
        [StandardCard("DMF_101t", 61290)]
        [StandardCard("DMF_105t", 61292)]
        [StandardCard("DMF_117t", 61666)]
        [StandardCard("DMF_117t2", 61667)]
        [StandardCard("DMF_118t", 62039)]
        [StandardCard("DMF_124t", 62074)]
        [StandardCard("DMF_163t", 61624)]
        [StandardCard("DMF_174t", 61623)]
        [StandardCard("DMF_184t", 61277)]
        [StandardCard("DMF_186a", 61668)]
        [StandardCard("DMF_244t", 61219)]
        [StandardCard("DMF_247t", 61270)]
        [StandardCard("DMF_248t", 61272)]
        [StandardCard("DMF_517a", 61630)]
        [StandardCard("DMF_526a", 61427)]
        [StandardCard("DMF_526e", 61250)]
        [StandardCard("DMF_701t", 61655)]
        [StandardCard("DMF_703t", 63268)]
        [StandardCard("DMF_703t2", 63269)]
        [StandardCard("DMF_730e", 61607)]
        [StandardCard("DMF_730t", 61608)]
        [StandardCard("SCH_307t", 59723)]
        [StandardCard("YOP_003t", 61976)]
        [StandardCard("YOP_011t", 61981)]
        [StandardCard("YOP_015e", 62002)]
        [StandardCard("YOP_015t", 62001)]
        [StandardCard("YOP_025t", 63080)]
        private static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            PastCorruptedEffects.Configure(card);
            PastCorruptedAdditionalEffects.Configure(card);
        }
    }
}
