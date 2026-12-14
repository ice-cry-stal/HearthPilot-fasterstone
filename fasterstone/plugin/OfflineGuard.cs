using System;
using System.IO;

internal static class SaveHold
{
    private static volatile bool held;
    internal static bool Held => held;
    internal static void Engage() { held = true; }
    internal static void Release() { held = false; }
    internal static void Require(string what)
    {
        if (held) throw new InvalidOperationException("Saves are on hold until the client checks pass: " + what);
    }
}

public static class OfflineGuard
{
    internal static void ValidateProfileFiles(string profile)
    {
        RejectReparsePoints(profile);
        RejectReparsePoints(profile + ".lock");
        RejectReparsePoints(profile + ".tmp");
        RejectReparsePoints(profile + ".restore.tmp");
        RejectReparsePoints(profile + ".restore-tmp");
        string directory = Path.GetDirectoryName(Path.GetFullPath(profile));
        RejectReparsePoints(Path.Combine(directory, "backups"));
        for (int version = 1; version <= 8; version++)
        {
            RejectReparsePoints(profile + ".v" + version + ".bak");
            RejectReparsePoints(profile + ".v" + version + ".bak.tmp");
        }
    }

    internal static void RejectReparsePoints(string path)
    {
        string full = Path.GetFullPath(path), current = Path.GetPathRoot(full);
        CheckComponent(current);
        foreach (string component in full.Substring(current.Length).Split(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar))
        {
            if (component.Length == 0) continue;
            current = Path.Combine(current, component);
            CheckComponent(current);
        }
    }

    private static void CheckComponent(string path)
    {
        try
        {
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException("Reparse profile component rejected: " + path);
        }
        catch (FileNotFoundException) { }
        catch (DirectoryNotFoundException) { }
    }
}
