using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

internal static class Setup {
    internal static string Install(string home, string startup) {
        Directory.CreateDirectory(home);
        string target = Path.Combine(home, Build.Id);
        if (!Directory.Exists(target)) {
            string stage = Path.Combine(home, ".install-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(stage);
            try {
                using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"))
                using (var archive = new ZipArchive(stream)) {
                    foreach (var entry in archive.Entries) {
                        string file = Path.GetFullPath(Path.Combine(stage, entry.FullName));
                        if (!file.StartsWith(stage + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                            throw new InvalidDataException(entry.FullName);
                        Directory.CreateDirectory(Path.GetDirectoryName(file));
                        using (var input = entry.Open())
                        using (var output = File.Open(file, FileMode.CreateNew)) input.CopyTo(output);
                    }
                }
                File.WriteAllText(Path.Combine(stage, "waiter.ini"), "[runtime]\r\npython=" +
                    Path.Combine(target, "runtime", "pythonw.exe") + "\r\n", Encoding.Unicode);
                Directory.Move(stage, target);
            } finally {
                if (Directory.Exists(stage)) Directory.Delete(stage, true);
            }
        }
        string waiter = Path.Combine(target, "PetWaiter.exe");
        if (!File.Exists(waiter) || !File.Exists(Path.Combine(target, "runtime", "pythonw.exe")))
            throw new IOException("Установленные файлы повреждены.");
        Directory.CreateDirectory(startup);
        string linkPath = Path.Combine(startup, "PetBubble Waiter.lnk");
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        try {
            dynamic link = shell.CreateShortcut(linkPath);
            try {
                string old = link.TargetPath;
                if (!String.IsNullOrEmpty(old) && !String.Equals(old, waiter, StringComparison.OrdinalIgnoreCase)) {
                    string previous = Path.Combine(Path.GetDirectoryName(old), "settings.json");
                    string settings = Path.Combine(target, "settings.json");
                    if (File.Exists(previous) && !File.Exists(settings)) File.Copy(previous, settings);
                }
                link.TargetPath = waiter;
                link.Arguments = "";
                link.WorkingDirectory = target;
                link.WindowStyle = 7;
                link.Save();
            } finally { Marshal.FinalReleaseComObject(link); }
        } finally { Marshal.FinalReleaseComObject(shell); }
        return waiter;
    }

    static string ChooseDirectory(string initial) {
        using (var form = new Form())
        using (var browse = new FolderBrowserDialog()) {
            form.Text = "Установка облачка питомца";
            form.StartPosition = FormStartPosition.CenterScreen;
            form.FormBorderStyle = FormBorderStyle.FixedDialog;
            form.MaximizeBox = form.MinimizeBox = false;
            form.ClientSize = new System.Drawing.Size(550, 142);
            var label = new Label { Text = "Папка установки", Left = 18, Top = 16, AutoSize = true };
            var path = new TextBox { Text = initial, Left = 18, Top = 43, Width = 416 };
            var select = new Button { Text = "Обзор…", Left = 444, Top = 41, Width = 88 };
            var install = new Button { Text = "Установить", Left = 315, Top = 96, Width = 110 };
            var cancel = new Button { Text = "Отмена", Left = 435, Top = 96, Width = 97,
                                      DialogResult = DialogResult.Cancel };
            select.Click += delegate {
                browse.Description = "Выберите папку установки";
                if (Directory.Exists(path.Text)) browse.SelectedPath = path.Text;
                if (browse.ShowDialog(form) == DialogResult.OK) path.Text = browse.SelectedPath;
            };
            install.Click += delegate {
                try {
                    string value = path.Text.Trim();
                    if (value.Length < 3 || value[1] != ':' || value[2] != Path.DirectorySeparatorChar)
                        throw new IOException("Укажите полный путь на локальном диске.");
                    path.Text = Path.GetFullPath(value);
                    if (new DriveInfo(Path.GetPathRoot(path.Text)).DriveType != DriveType.Fixed)
                        throw new IOException("Выберите локальный фиксированный диск.");
                    form.DialogResult = DialogResult.OK;
                } catch (Exception e) { MessageBox.Show(form, e.Message, form.Text); }
            };
            form.Controls.AddRange(new Control[] { label, path, select, install, cancel });
            form.AcceptButton = install;
            form.CancelButton = cancel;
            return form.ShowDialog() == DialogResult.OK ? path.Text : null;
        }
    }

    [STAThread]
    static int Main() {
        bool first;
        using (var installation = new Mutex(true, @"Local\PetBubble.Setup", out first)) {
            if (!first) return 0;
            try {
                var home = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                                        "Programs", "PetBubble");
                Application.EnableVisualStyles();
                home = ChooseDirectory(home);
                if (home == null) return 0;
                string waiter = Install(home, Environment.GetFolderPath(Environment.SpecialFolder.Startup));
                Process.Start(new ProcessStartInfo(waiter) { WorkingDirectory = Path.GetDirectoryName(waiter),
                                                           UseShellExecute = false });
                MessageBox.Show("Облачко установлено. При входе в Windows ожидатель запустится автоматически.",
                                "Облачко питомца", MessageBoxButtons.OK, MessageBoxIcon.Information);
                return 0;
            } catch (Exception e) {
                MessageBox.Show(e.Message, "Не удалось установить облачко", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
        }
    }
}
