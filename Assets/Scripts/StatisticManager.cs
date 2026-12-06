using UnityEngine;
using System.IO;
using System.Diagnostics;
using System.Threading.Tasks;

public class StatisticsManager : MonoBehaviour
{
    [Header("Настройки файла")]
    public string exeFileName = "analytics.exe";
    public string internalFolderName = "_internal"; // Название служебной папки PyInstaller

    private const string MacFolderName = "analytics_mac";
    private const string MacExeName = "analytics(gtg)";
    private const string MacZipName = "analytics_mac.zip";
    private const string MacReadyMarker = ".ready";

    private static readonly object _prepLock = new object();
    private static Task _prepareTask;

    private static bool IsMacPlatform =>
        Application.platform == RuntimePlatform.OSXPlayer ||
        Application.platform == RuntimePlatform.OSXEditor;

    void Start()
    {
        StartPrepareInBackground(exeFileName, internalFolderName);
    }

    private static void StartPrepareInBackground(string winExeName = "analytics.exe", string winInternalName = "_internal")
    {
        // Capture Unity main-thread paths before entering Task.Run
        string streamingPath = Application.streamingAssetsPath;
        string persistentPath = Application.persistentDataPath;
        bool isMac = IsMacPlatform;

        lock (_prepLock)
        {
            if (_prepareTask != null && !_prepareTask.IsCompleted)
                return;

            _prepareTask = Task.Run(() =>
            {
                if (isMac)
                    EnsureMacAnalyticsReady(streamingPath, persistentPath);
                else
                    EnsureWindowsAnalyticsReady(streamingPath, persistentPath, winExeName, winInternalName);
            });
        }
    }

    private static void EnsureWindowsAnalyticsReady(string streamingPath, string persistentPath, string winExeName, string winInternalName)
    {
        Directory.CreateDirectory(persistentPath);

        // 1. Копируем сам analytics.exe
        string targetExePath = Path.Combine(persistentPath, winExeName);
        string sourceExePath = Path.Combine(streamingPath, winExeName);

        if (!File.Exists(targetExePath))
        {
            if (File.Exists(sourceExePath))
            {
                try
                {
                    File.Copy(sourceExePath, targetExePath);
                    UnityEngine.Debug.Log("Экзешка успешно скопирована в AppData!");
                }
                catch (System.Exception ex)
                {
                    UnityEngine.Debug.LogWarning("Ошибка копирования exe: " + ex.Message);
                }
            }
            else
            {
                UnityEngine.Debug.LogError("Файл analytics.exe не найден в StreamingAssets!");
            }
        }

        // 2. Копируем папку _internal асинхронно, чтобы не вешать главный поток
        string sourceFolderPath = Path.Combine(streamingPath, winInternalName);
        string targetFolderPath = Path.Combine(persistentPath, winInternalName);

        if (Directory.Exists(sourceFolderPath) && !Directory.Exists(targetFolderPath))
        {
            UnityEngine.Debug.Log("Начинаем фоновое копирование папки _internal в AppData...");
            try
            {
                CopyDirectory(sourceFolderPath, targetFolderPath);
                UnityEngine.Debug.Log("<color=green>Папка _internal успешно скопирована в AppData в фоне!</color>");
            }
            catch (System.Exception ex)
            {
                UnityEngine.Debug.LogWarning("Ошибка фонового копирования: " + ex.Message);
            }
        }
    }

    private static void EnsureMacAnalyticsReady(string streamingPath, string persistentPath)
    {
        string macDir = Path.Combine(persistentPath, MacFolderName);
        string macExePath = Path.Combine(macDir, MacExeName);
        string readyFile = Path.Combine(macDir, MacReadyMarker);

        if (File.Exists(readyFile) && File.Exists(macExePath))
            return;

        string sourceZip = Path.Combine(streamingPath, MacZipName);
        if (!File.Exists(sourceZip))
        {
            UnityEngine.Debug.LogError($"[StatisticsManager] Mac analytics archive not found: {sourceZip}");
            return;
        }

        string tempDir = Path.Combine(persistentPath, MacFolderName + "_tmp");
        try
        {
            if (Directory.Exists(tempDir)) Directory.Delete(tempDir, true);
            Directory.CreateDirectory(tempDir);

            UnityEngine.Debug.Log("[StatisticsManager] Распаковка аналитики для macOS...");

            // Native macOS unzip is fast; fallback to .NET ZipFile if needed
            int unzipCode = RunCommand("/usr/bin/unzip", $"-qq -o \"{sourceZip}\" -d \"{tempDir}\"");
            if (unzipCode != 0 || !File.Exists(Path.Combine(tempDir, MacExeName)))
            {
                if (Directory.Exists(tempDir)) Directory.Delete(tempDir, true);
                Directory.CreateDirectory(tempDir);
                System.IO.Compression.ZipFile.ExtractToDirectory(sourceZip, tempDir);
            }

            if (Directory.Exists(macDir)) Directory.Delete(macDir, true);
            Directory.Move(tempDir, macDir);

            // Restore Unix +x permissions stripped on Windows/zip and clear quarantine flag
            RunCommand("/bin/chmod", $"-R +x \"{macDir}\"");
            RunCommand("/usr/bin/xattr", $"-dr com.apple.quarantine \"{macDir}\"");

            File.WriteAllText(readyFile, "ok");
            UnityEngine.Debug.Log("<color=green>[StatisticsManager] Аналитика для macOS готова к запуску!</color>");
        }
        catch (System.Exception ex)
        {
            UnityEngine.Debug.LogError("[StatisticsManager] Ошибка подготовки аналитики для macOS: " + ex.Message);
            try { if (Directory.Exists(tempDir)) Directory.Delete(tempDir, true); } catch { }
        }
    }

    private static int RunCommand(string fileName, string arguments)
    {
        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = fileName,
                Arguments = arguments,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true
            };
            using (var proc = Process.Start(psi))
            {
                proc?.WaitForExit();
                return proc != null ? proc.ExitCode : -1;
            }
        }
        catch
        {
            return -1;
        }
    }

    // Рекурсивный метод для полного копирования папки со всеми подпапками и файлами
    private static void CopyDirectory(string sourceDir, string targetDir)
    {
        Directory.CreateDirectory(targetDir);

        // Копируем все файлы в текущей директории
        foreach (string filePath in Directory.GetFiles(sourceDir))
        {
            string fileName = Path.GetFileName(filePath);
            // Пропускаем .meta файлы Unity, если они попали туда
            if (fileName.EndsWith(".meta")) continue;

            string destFilePath = Path.Combine(targetDir, fileName);
            File.Copy(filePath, destFilePath, true);
        }

        // Рекурсивно копируем все подпапки
        foreach (string subDir in Directory.GetDirectories(sourceDir))
        {
            string subDirName = Path.GetFileName(subDir);
            string destSubDir = Path.Combine(targetDir, subDirName);
            CopyDirectory(subDir, destSubDir);
        }
    }

    public void OpenStatisticsApp()
    {
        LaunchAnalytics(exeFileName, internalFolderName);
    }

    public static void LaunchAnalytics(string winExeName = "analytics.exe", string winInternalName = "_internal")
    {
        try
        {
            // Ensure background preparation was started and finished
            StartPrepareInBackground(winExeName, winInternalName);
            _prepareTask?.Wait();

            if (IsMacPlatform)
            {
                string macDir = Path.Combine(Application.persistentDataPath, MacFolderName);
                string targetPath = Path.Combine(macDir, MacExeName);
                if (!File.Exists(targetPath))
                {
                    UnityEngine.Debug.LogError("[StatisticsManager] Исполняемый файл аналитики для macOS не найден: " + targetPath);
                    return;
                }

                // Guarantee execute bit before launching
                RunCommand("/bin/chmod", $"+x \"{targetPath}\"");

                ProcessStartInfo startInfo = new ProcessStartInfo
                {
                    FileName = targetPath,
                    WorkingDirectory = Application.persistentDataPath,
                    UseShellExecute = false
                };
                Process.Start(startInfo);
                UnityEngine.Debug.Log("<color=green>Успешный запуск аналитики на macOS: </color>" + targetPath);
            }
            else
            {
                string targetPath = Path.Combine(Application.persistentDataPath, winExeName);
                if (File.Exists(targetPath))
                {
                    ProcessStartInfo startInfo = new ProcessStartInfo
                    {
                        FileName = targetPath,
                        WorkingDirectory = Application.persistentDataPath
                    };
                    Process.Start(startInfo);
                    UnityEngine.Debug.Log("<color=green>Успешный запуск аналитики из AppData: </color>" + targetPath);
                }
                else
                {
                    UnityEngine.Debug.LogError("<color=red>Файл не найден в AppData!</color> Искал здесь: " + targetPath);
                }
            }
        }
        catch (System.Exception e)
        {
            UnityEngine.Debug.LogError("Ошибка запуска аналитики: " + e.Message);
        }
    }
}