using System;
using System.Collections.Generic;

internal static class GameLanguage
{
    internal const string Default = "enUS";
    internal static readonly string[] Locales = { "enUS", "deDE", "esES", "esMX", "frFR", "itIT", "jaJP", "koKR", "plPL", "ptBR", "ruRU", "thTH", "zhCN", "zhTW" };
    private static readonly Dictionary<string, string> names = new Dictionary<string, string>(StringComparer.Ordinal) {
        { "enUS", "English" }, { "deDE", "German" }, { "esES", "Spanish (ES)" }, { "esMX", "Spanish (MX)" }, { "frFR", "French" },
        { "itIT", "Italian" }, { "jaJP", "Japanese" }, { "koKR", "Korean" }, { "plPL", "Polish" }, { "ptBR", "Portuguese" },
        { "ruRU", "Russian" }, { "thTH", "Thai" }, { "zhCN", "Chinese (CN)" }, { "zhTW", "Chinese (TW)" }
    };

    internal static bool Known(string locale) => locale != null && names.ContainsKey(locale);
}
