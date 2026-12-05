#define _UNICODE
#define UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <shellapi.h>
#include <shlwapi.h>
#include <wchar.h>
#include <stdint.h>
#include <stdlib.h>

#define TIMER_FAST_ID 1
#define TIMER_SLOW_ID 2

static wchar_t g_dir[MAX_PATH];
static wchar_t g_ini[MAX_PATH];
static wchar_t g_python[MAX_PATH];

static HWND g_target = NULL;
static DWORD g_selected_pid = 0;

static void enable_dpi_awareness(void) {
    HMODULE u32 = GetModuleHandleW(L"user32.dll");
    if (!u32) return;
    typedef BOOL (WINAPI *SetDpiCtxFn)(HANDLE);
    SetDpiCtxFn fn = (SetDpiCtxFn)(void *)GetProcAddress(u32, "SetProcessDpiAwarenessContext");
    if (fn) fn((HANDLE)(intptr_t)-4);
}

static BOOL is_standard_user(void) {
    HANDLE token = NULL;
    TOKEN_ELEVATION elev = {0};
    DWORD bytes = 0;
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return FALSE;
    BOOL ok = GetTokenInformation(token, TokenElevation, &elev, sizeof(elev), &bytes);
    CloseHandle(token);
    return ok && !elev.TokenIsElevated;
}

static BOOL resolve_python_path(void) {
    DWORD len = GetPrivateProfileStringW(L"runtime", L"python", L"", g_python, MAX_PATH, g_ini);
    if (!len || len >= MAX_PATH - 1 ||
        !((g_python[0] >= L'A' && g_python[0] <= L'Z') || (g_python[0] >= L'a' && g_python[0] <= L'z')) ||
        g_python[1] != L':' || g_python[2] != L'\\' ||
        _wcsicmp(PathFindFileNameW(g_python), L"pythonw.exe")) return FALSE;
    wchar_t root[] = {g_python[0], L':', L'\\', 0};
    if (GetDriveTypeW(root) != DRIVE_FIXED) return FALSE;
    DWORD attrs = GetFileAttributesW(g_python);
    return attrs != INVALID_FILE_ATTRIBUTES && !(attrs & FILE_ATTRIBUTE_DIRECTORY);
}

static BOOL CALLBACK inspect_window(HWND hwnd, LPARAM unused) {
    (void)unused;
    if (!IsWindowVisible(hwnd) || IsIconic(hwnd)) return TRUE;

    RECT rc;
    if (!GetWindowRect(hwnd, &rc)) return TRUE;
    LONGLONG w = (LONGLONG)rc.right - rc.left;
    LONGLONG h = (LONGLONG)rc.bottom - rc.top;
    if (w < 24 || h < 24) return TRUE;

    LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
    LONG_PTR ex = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
    /* Окно питомца в Electron/Chromium не имеет стандартной рамки с кнопками закрытия/изменения размера */
    if ((style & WS_CAPTION) == WS_CAPTION || (style & WS_THICKFRAME) == WS_THICKFRAME) return TRUE;
    /* Игнорируем системные всплывающие подсказки/меню без WS_EX_LAYERED или WS_EX_TOPMOST */
    if (!(ex & (WS_EX_TOPMOST | WS_EX_LAYERED | WS_EX_TOOLWINDOW))) return TRUE;

    DWORD pid = 0;
    if (!GetWindowThreadProcessId(hwnd, &pid) || !pid) return TRUE;
    HANDLE proc = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!proc) return TRUE;

    wchar_t img[MAX_PATH] = {0};
    DWORD img_cap = MAX_PATH;
    BOOL has_img = QueryFullProcessImageNameW(proc, 0, img, &img_cap);
    CloseHandle(proc);
    if (!has_img) return TRUE;

    const wchar_t *base = PathFindFileNameW(img);
    if (_wcsicmp(base, L"Codex.exe") != 0 && _wcsicmp(base, L"ChatGPT.exe") != 0) return TRUE;

    /* Исключаем вложенные утилиты внутри папки resources */
    wchar_t parent[MAX_PATH];
    wmemcpy(parent, img, wcslen(img) + 1);
    PathRemoveFileSpecW(parent);
    if (!_wcsicmp(PathFindFileNameW(parent), L"resources")) return TRUE;

    g_target = hwnd;
    g_selected_pid = pid;
    return FALSE;
}

static void CALLBACK on_win_event(HWINEVENTHOOK hook, DWORD ev, HWND hwnd,
                                  LONG id_obj, LONG id_child, DWORD thread, DWORD time) {
    (void)hook; (void)ev; (void)thread; (void)time;
    if (!g_target && hwnd && id_obj == OBJID_WINDOW && id_child == CHILDID_SELF &&
        GetAncestor(hwnd, GA_ROOT) == hwnd) {
        inspect_window(hwnd, 0);
        if (g_target) PostQuitMessage(0);
    }
}

static BOOL parse_resume_handle(const wchar_t *str, HANDLE *out) {
    if (!str || !*str) return FALSE;
    wchar_t *end = NULL;
    errno = 0;
    unsigned long long val = _wcstoui64(str, &end, 10);
    if (errno == ERANGE || end == str || *end != L'\0' || val == 0) return FALSE;
    HANDLE h = (HANDLE)(uintptr_t)val;
    DWORD flags = 0;
    if (!GetHandleInformation(h, &flags)) return FALSE;
    SetHandleInformation(h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT);
    *out = h;
    return TRUE;
}

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, LPWSTR raw_args, int show) {
    (void)inst; (void)prev; (void)raw_args; (void)show;
    enable_dpi_awareness();

    DWORD dir_len = GetModuleFileNameW(NULL, g_dir, MAX_PATH);
    if (!dir_len || dir_len >= MAX_PATH || !PathRemoveFileSpecW(g_dir) ||
        !PathCombineW(g_ini, g_dir, L"waiter.ini")) {
        return 1;
    }

    if (!is_standard_user()) {
        MessageBoxW(NULL, L"Запустите облачко из обычной сессии без прав администратора.", L"Облачко", MB_ICONERROR);
        return 1;
    }

    int argc = 0;
    LPWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) return 1;

    BOOL opt_resume = (argc >= 3 && !_wcsicmp(argv[1], L"--resume"));
    HANDLE lock = NULL;

    if (opt_resume) {
        if (!parse_resume_handle(argv[2], &lock)) {
            LocalFree(argv);
            return 2;
        }
    } else {
        SECURITY_ATTRIBUTES sa = {sizeof(sa), NULL, TRUE};
        lock = CreateMutexW(&sa, FALSE, L"Local\\PetBubbleHandoffV3");
        if (!lock) {
            LocalFree(argv);
            return 1;
        }
        if (GetLastError() == ERROR_ALREADY_EXISTS) {
            CloseHandle(lock);
            LocalFree(argv);
            return 0;
        }
    }
    LocalFree(argv);

    if (!resolve_python_path()) {
        MessageBoxW(NULL, L"Не найден pythonw.exe. Проверьте путь в waiter.ini.", L"Облачко", MB_ICONERROR);
        CloseHandle(lock);
        return 1;
    }

    EnumWindows(inspect_window, 0);
    if (!g_target) {
        HWINEVENTHOOK hook = SetWinEventHook(
            EVENT_OBJECT_CREATE, EVENT_OBJECT_SHOW, NULL,
            on_win_event, 0, 0, WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS);
        UINT_PTR t_fast = SetTimer(NULL, TIMER_FAST_ID, 250, NULL);
        UINT_PTR t_slow = 0;
        int fast_ticks = 0;

        MSG msg;
        while (GetMessageW(&msg, NULL, 0, 0) > 0) {
            if (msg.message == WM_TIMER && !g_target) {
                EnumWindows(inspect_window, 0);
                if (g_target) break;
                if (t_fast && msg.wParam == t_fast && ++fast_ticks >= 12) {
                    t_slow = SetTimer(NULL, TIMER_SLOW_ID, 2000, NULL);
                    if (t_slow) {
                        KillTimer(NULL, t_fast);
                        t_fast = 0;
                    }
                }
            }
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        if (t_fast) KillTimer(NULL, t_fast);
        if (t_slow) KillTimer(NULL, t_slow);
        if (hook) UnhookWinEvent(hook);
    }

    if (!g_target) {
        CloseHandle(lock);
        return 0;
    }

    wchar_t cmd[2048];
    int cmd_len = swprintf(cmd, 2048, L"\"%ls\" -B \"%ls\\pet_reply.py\" %lu %llu %llu",
                           g_python, g_dir, (unsigned long)g_selected_pid,
                           (unsigned long long)(uintptr_t)g_target,
                           (unsigned long long)(uintptr_t)lock);
    if (cmd_len <= 0 || cmd_len >= 2048) {
        CloseHandle(lock);
        return 1;
    }

    SIZE_T attr_size = 0;
    InitializeProcThreadAttributeList(NULL, 1, 0, &attr_size);
    STARTUPINFOEXW si = {0};
    si.StartupInfo.cb = sizeof(si);
    si.lpAttributeList = HeapAlloc(GetProcessHeap(), 0, attr_size);
    if (!si.lpAttributeList) {
        CloseHandle(lock);
        return 1;
    }

    PROCESS_INFORMATION pi = {0};
    BOOL initialized = InitializeProcThreadAttributeList(si.lpAttributeList, 1, 0, &attr_size);
    BOOL ok = initialized &&
              UpdateProcThreadAttribute(si.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                        &lock, sizeof(lock), NULL, NULL) &&
              CreateProcessW(g_python, cmd, NULL, NULL, TRUE,
                             CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT,
                             NULL, g_dir, &si.StartupInfo, &pi);

    if (initialized) DeleteProcThreadAttributeList(si.lpAttributeList);
    HeapFree(GetProcessHeap(), 0, si.lpAttributeList);

    if (!ok) {
        CloseHandle(lock);
        MessageBoxW(NULL, L"Не удалось запустить pet_reply.py.", L"Облачко", MB_ICONERROR);
        return 1;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    CloseHandle(lock);
    return 0;
}
