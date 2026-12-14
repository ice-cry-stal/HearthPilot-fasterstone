using System.Runtime.CompilerServices;
using System.Xml.Linq;
using SabberStoneCore.Config;
using SabberStoneCore.Model;

internal sealed class ExperimentMeta(OfflinePoolPolicy policy)
{
    private readonly Lazy<OfflinePoolManifest> manifest = new(policy.BuildManifest);
    public string Id => policy.ActiveMetaId;
    public bool IsStandard(Card card) => policy.IsStandard(card);
    public OfflinePoolManifest Manifest => manifest.Value;

    public static ExperimentMeta Load(string id)
    {
        var installed = OfflinePoolPolicy.Load();
        if (id == installed.ActiveMetaId) return new ExperimentMeta(installed);
        if (!installed.Metas.Any(meta => meta.Id == id))
            throw new ArgumentException($"Unknown SoloStone meta: {id}.");

        using var stream = typeof(OfflinePoolPolicy).Assembly
            .GetManifestResourceStream("SabberStoneCore.Resources.OfflinePoolCatalog.xml");
        var catalog = XDocument.Load(stream ?? throw new InvalidDataException("Missing offline pool catalog."));
        var root = catalog.Root!;
        var metas = root.Element("Metas")!.Elements("Meta").ToArray();
        var selected = metas.Single(meta => (string)meta.Attribute("id") == id);
        var sets = Values([selected], "Set", "name");
        var extras = Values([selected], "ExtraCard", "cardId");
        var knownSets = Values(metas, "Set", "name");
        var knownExtras = Values(metas, "ExtraCard", "cardId");

        // Same catalog selection as the upstream KnownMetaProofFixture.
        root.SetAttributeValue("activeMeta", id);
        root.Element("Sets")!.ReplaceNodes(selected.Elements("Set")
            .Select(set => new XElement("Set", new XAttribute("name", (string)set.Attribute("name")))));
        foreach (var card in root.Element("Members")!.Elements("Card"))
        {
            string set = (string)card.Attribute("set"), cardId = (string)card.Attribute("cardId");
            string scope = sets.Contains(set) || extras.Contains(cardId) ? "Standard"
                : knownSets.Contains(set) || knownExtras.Contains(cardId) ? "Inactive" : "Past";
            card.SetAttributeValue("scope", scope);
        }
        return new ExperimentMeta(ParsePolicy(null, catalog));
    }

    private static HashSet<string> Values(IEnumerable<XElement> metas, string element, string attribute) =>
        metas.SelectMany(meta => meta.Elements(element)).Select(row => (string)row.Attribute(attribute))
            .ToHashSet(StringComparer.Ordinal);

    [UnsafeAccessor(UnsafeAccessorKind.StaticMethod, Name = "Parse")]
    private static extern OfflinePoolPolicy ParsePolicy(OfflinePoolPolicy _, XDocument catalog);

    [UnsafeAccessor(UnsafeAccessorKind.Method, Name = "set_ReplayPools")]
    internal static extern void UseManifest(GameConfig config, OfflinePoolManifest manifest);
}
