using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;

internal static class Launcher
{
    private static string Quote(string value)
    {
        var result = new StringBuilder("\"");
        int backslashes = 0;
        foreach (char character in value)
        {
            if (character == '\\')
            {
                backslashes++;
                continue;
            }
            if (character == '"')
                result.Append('\\', backslashes * 2 + 1);
            else
                result.Append('\\', backslashes);
            result.Append(character);
            backslashes = 0;
        }
        result.Append('\\', backslashes * 2);
        result.Append('"');
        return result.ToString();
    }

    private static int Main(string[] arguments)
    {
        try
        {
            string name = Path.GetFileNameWithoutExtension(Assembly.GetExecutingAssembly().Location);
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string[] runtime = File.ReadAllLines(Path.Combine(local, "CodexProfileManager", "runtime.txt"));
            if (runtime.Length != 2 || !name.StartsWith("codex-", StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("Invalid Codex Profile Manager installation.");
            var options = new StringBuilder("-X utf8 ");
            options.Append(Quote(runtime[1])).Append(' ').Append(Quote(name.Substring("codex-".Length)));
            foreach (string argument in arguments)
                options.Append(' ').Append(Quote(argument));
            // Each attached console process receives Ctrl+C. The child handles it directly.
            Console.CancelKeyPress += (sender, eventArgs) => eventArgs.Cancel = true;
            using (Process child = Process.Start(new ProcessStartInfo(runtime[0], options.ToString()) {
                UseShellExecute = false
            }))
            {
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        catch (Exception error)
        {
            Console.Error.WriteLine("Codex Profile Manager: " + error.Message);
            return 1;
        }
    }
}
