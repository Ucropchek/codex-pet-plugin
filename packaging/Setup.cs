using System;
using System.Diagnostics;
using System.Collections.Generic;
using System.Net;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

internal static class Setup {
    internal static string Install(string home, string startup, Action<int> progress = null) {
        Directory.CreateDirectory(home);
        string target = Path.Combine(home, Build.Id);
        if (!Directory.Exists(target)) {
            string stage = Path.Combine(home, ".install-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(stage);
            try {
                using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"))
                using (var archive = new ZipArchive(stream)) {
                    int completed = 0;
                    foreach (var entry in archive.Entries) {
                        string file = Path.GetFullPath(Path.Combine(stage, entry.FullName));
                        if (!file.StartsWith(stage + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                            throw new InvalidDataException(entry.FullName);
                        Directory.CreateDirectory(Path.GetDirectoryName(file));
                        using (var input = entry.Open())
                        using (var output = File.Open(file, FileMode.CreateNew)) input.CopyTo(output);
                        if (progress != null) progress(++completed * 95 / archive.Entries.Count);
                    }
                }
                File.WriteAllText(Path.Combine(stage, "waiter.ini"), "[runtime]\r\npython=" +
                    Path.Combine(target, "runtime", "pythonw.exe") + "\r\n", Encoding.Unicode);
                File.WriteAllText(Path.Combine(stage, "petbubble.version"), Build.Version);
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
                if (!String.Equals(old, waiter, StringComparison.OrdinalIgnoreCase)) StopInstalled(old);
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

    static string InstalledWaiter(string startup) {
        string shortcut = Path.Combine(startup, "PetBubble Waiter.lnk");
        if (!File.Exists(shortcut)) return null;
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        try {
            dynamic link = shell.CreateShortcut(shortcut);
            try {
                string target = link.TargetPath;
                return IsVersionFolder(Path.GetDirectoryName(target)) &&
                    String.Equals(Path.GetFileName(target), "PetWaiter.exe", StringComparison.OrdinalIgnoreCase)
                    && File.Exists(target) ? target : null;
            } finally { Marshal.FinalReleaseComObject(link); }
        } finally { Marshal.FinalReleaseComObject(shell); }
    }

    static bool IsVersionFolder(string folder) {
        return !String.IsNullOrEmpty(folder) && Regex.IsMatch(Path.GetFileName(folder), "^[a-f0-9]{20}$")
            && File.Exists(Path.Combine(folder, "waiter.ini"))
            && File.Exists(Path.Combine(folder, "PetWaiter.exe"))
            && File.Exists(Path.Combine(folder, "runtime", "pythonw.exe"))
            && (File.GetAttributes(folder) & FileAttributes.ReparsePoint) == 0;
    }

    static void StopInstalled(string waiter) {
        if (String.IsNullOrEmpty(waiter)) return;
        string folder = Path.GetDirectoryName(waiter);
        if (!IsVersionFolder(folder)) return;
        foreach (var name in new[] { "PetWaiter", "pythonw" }) {
            string expected = name == "PetWaiter" ? waiter : Path.Combine(folder, "runtime", "pythonw.exe");
            foreach (var process in Process.GetProcessesByName(name)) {
                using (process) {
                    try {
                        if (!String.Equals(process.MainModule.FileName, expected, StringComparison.OrdinalIgnoreCase))
                            continue;
                        process.Kill();
                        if (!process.WaitForExit(5000)) throw new IOException("Не удалось остановить облачко.");
                    } catch (InvalidOperationException) { }
                    catch (System.ComponentModel.Win32Exception) { if (!process.HasExited) throw; }
                }
            }
        }
    }

    static void Uninstall(string waiter, string startup, Action<int> progress) {
        var folders = new List<string>();
        foreach (var folder in Directory.GetDirectories(Path.GetDirectoryName(Path.GetDirectoryName(waiter))))
            if (IsVersionFolder(folder)) folders.Add(folder);
        foreach (var folder in folders) StopInstalled(Path.Combine(folder, "PetWaiter.exe"));
        int done = 0;
        foreach (var folder in folders) {
            Directory.Delete(folder, true);
            progress(++done * 95 / folders.Count);
        }
        File.Delete(Path.Combine(startup, "PetBubble Waiter.lnk"));
    }

    static void RunWithProgress(string caption, Action<Action<int>> operation) {
        Exception error = null;
        bool finished = false;
        using (var form = new Form { Text = caption, Width = 460, Height = 115,
                                    StartPosition = FormStartPosition.CenterScreen,
                                    FormBorderStyle = FormBorderStyle.FixedDialog, MaximizeBox = false }) {
            var bar = new ProgressBar { Left = 18, Top = 20, Width = 408, Height = 22 };
            form.Controls.Add(bar);
            form.FormClosing += delegate(object sender, FormClosingEventArgs e) { e.Cancel = !finished; };
            form.Shown += delegate {
                var worker = new Thread(delegate() {
                    try { operation(value => form.BeginInvoke(new Action(() => bar.Value = value))); }
                    catch (Exception e) { error = e; }
                    form.BeginInvoke(new Action(() => { finished = true; form.Close(); }));
                });
                worker.SetApartmentState(ApartmentState.STA);
                worker.Start();
            };
            form.ShowDialog();
        }
        if (error != null) throw error;
    }

    const string Repository = "Ucropchek/codex-pet-plugin";

    static HttpWebRequest Request(string url) {
        var request = (HttpWebRequest)WebRequest.Create(url);
        request.UserAgent = "PetBubble-Setup";
        request.Timeout = 5000;
        request.ReadWriteTimeout = 10000;
        return request;
    }

    sealed class Release {
        public Version Version;
        public string Tag;
        public string Digest;
    }

    static Release LatestRelease() {
        using (var response = Request("https://api.github.com/repos/" + Repository + "/releases/latest").GetResponse())
        using (var reader = new StreamReader(response.GetResponseStream())) {
            var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
            string tag = data["tag_name"] as string;
            Version version;
            if (tag == null || !Regex.IsMatch(tag, @"^v?[0-9]+\.[0-9]+\.[0-9]+$") ||
                !Version.TryParse(tag.TrimStart('v'), out version)) return null;
            foreach (Dictionary<string, object> asset in (System.Collections.IEnumerable)data["assets"]) {
                object digest;
                if ((string)asset["name"] == "Setup.exe" && asset.TryGetValue("digest", out digest)
                    && digest is string && Regex.IsMatch((string)digest, @"^sha256:[0-9a-f]{64}$"))
                    return new Release { Tag = tag, Version = version, Digest = ((string)digest).Substring(7) };
            }
            return null;
        }
    }

    static string Download(Release release, Action<int> progress) {
        string dir = Path.Combine(Path.GetTempPath(), "PetBubble-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(dir);
        string file = Path.Combine(dir, "Setup.exe");
        try {
            using (var response = Request("https://github.com/" + Repository + "/releases/download/" +
                                          release.Tag + "/Setup.exe").GetResponse())
            using (var input = response.GetResponseStream())
            using (var output = File.Create(file)) {
                byte[] buffer = new byte[65536];
                long loaded = 0;
                int count, percent = -1;
                while ((count = input.Read(buffer, 0, buffer.Length)) != 0) {
                    loaded += count;
                    if (loaded > 256L * 1024 * 1024) throw new IOException("Сборка слишком большая.");
                    output.Write(buffer, 0, count);
                    if (response.ContentLength > 0) {
                        int next = (int)Math.Min(99, loaded * 100 / response.ContentLength);
                        if (next != percent) progress(percent = next);
                    }
                }
            }
            using (var input = File.OpenRead(file))
            using (var sha = SHA256.Create()) {
                string hash = BitConverter.ToString(sha.ComputeHash(input)).Replace("-", "").ToLowerInvariant();
                if (hash != release.Digest) throw new IOException("Контрольная сумма сборки не совпала.");
            }
            progress(100);
            return file;
        } catch { Directory.Delete(dir, true); throw; }
    }

    static void StartWaiter(string waiter) {
        using (Process.Start(new ProcessStartInfo(waiter) {
            WorkingDirectory = Path.GetDirectoryName(waiter),
            UseShellExecute = false,
            CreateNoWindow = true
        })) { }
    }

    [STAThread]
    static int Main(string[] args) {
        using (var mutex = new Mutex(false, @"Local\PetBubble.Setup")) {
            bool acquired;
            try { acquired = mutex.WaitOne(args.Length == 2 ? 15000 : 0); }
            catch (AbandonedMutexException) { acquired = true; }
            if (!acquired) return 1;
            try {
                Application.EnableVisualStyles();
                ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
                string startup = Environment.GetFolderPath(Environment.SpecialFolder.Startup);
                string installed = InstalledWaiter(startup);
                string home = installed == null ? Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "PetBubble")
                    : Path.GetDirectoryName(Path.GetDirectoryName(installed));
                if (args.Length != 0 && (args.Length != 2 || args[0] != "--update-from"
                    || !String.Equals(args[1], installed, StringComparison.OrdinalIgnoreCase))) return 2;
                if (args.Length == 0 && installed != null) {
                    StartWaiter(installed);
                    string marker = Path.Combine(Path.GetDirectoryName(installed), "petbubble.version");
                    Version current = File.Exists(marker) ? Version.Parse(File.ReadAllText(marker)) : new Version(0, 0, 0);
                    Release latest = null;
                    string status = "Обновлений нет.";
                    try { RunWithProgress("Проверка обновлений…", p => { latest = LatestRelease(); p(100); }); }
                    catch (WebException e) {
                        var response = e.Response as HttpWebResponse;
                        status = response != null && response.StatusCode == HttpStatusCode.NotFound
                            ? "На GitHub пока нет релиза." : "GitHub недоступен. Повторите проверку позже.";
                        if (response != null) response.Dispose();
                    }
                    bool remoteUpdate = latest != null && latest.Version > current && latest.Version > Version.Parse(Build.Version);
                    bool bundledUpdate = Version.Parse(Build.Version) > current;
                    using (var form = new Form { Text = "Обслуживание PetBubble", Width = 505, Height = 155,
                        StartPosition = FormStartPosition.CenterScreen, FormBorderStyle = FormBorderStyle.FixedDialog,
                        MaximizeBox = false }) {
                        var label = new Label { Left = 16, Top = 16, Width = 455, Height = 32,
                            Text = remoteUpdate || bundledUpdate ? "Доступно обновление " +
                                (remoteUpdate ? latest.Version.ToString() : Build.Version) : status };
                        var update = new Button { Left = 16, Top = 60, Width = 130, Text = "Обновить",
                            Enabled = remoteUpdate || bundledUpdate, DialogResult = DialogResult.OK };
                        var remove = new Button { Left = 156, Top = 60, Width = 130, Text = "Удалить", DialogResult = DialogResult.Abort };
                        var close = new Button { Left = 296, Top = 60, Width = 130, Text = "Закрыть", DialogResult = DialogResult.Cancel };
                        form.Controls.AddRange(new Control[] { label, update, remove, close });
                        form.CancelButton = close;
                        var choice = form.ShowDialog();
                        if (choice == DialogResult.Abort) {
                            if (MessageBox.Show("Удалить PetBubble и его настройки?", form.Text, MessageBoxButtons.YesNo,
                                                MessageBoxIcon.Question) == DialogResult.Yes) {
                                RunWithProgress("Удаление PetBubble…", p => Uninstall(installed, startup, p));
                                MessageBox.Show("PetBubble удалён.", form.Text);
                            }
                            return 0;
                        }
                        if (choice != DialogResult.OK) return 0;
                    }
                    if (remoteUpdate) {
                        string downloaded = null;
                        RunWithProgress("Скачивание обновления…", p => downloaded = Download(latest, p));
                        Process.Start(new ProcessStartInfo(downloaded, "--update-from \"" + installed + "\"") {
                            UseShellExecute = false });
                        return 0;
                    }
                }
                if (installed == null) home = ChooseDirectory(home);
                if (home == null) return 0;
                string waiter = null;
                RunWithProgress("Установка PetBubble…", p => waiter = Install(home, startup, p));
                StartWaiter(waiter);
                MessageBox.Show("Облачко установлено. При входе в Windows ожидатель запустится автоматически.",
                                "Облачко питомца", MessageBoxButtons.OK, MessageBoxIcon.Information);
                return 0;
            } catch (Exception e) {
                MessageBox.Show(e.Message, "Операция PetBubble не завершена", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            } finally { mutex.ReleaseMutex(); }
        }
    }
}
