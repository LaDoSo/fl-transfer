#include <Python.h>
#include <mach-o/dyld.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(int argc, char **argv) {
    char executable[PATH_MAX], resolved[PATH_MAX];
    uint32_t size = sizeof executable;
    if (_NSGetExecutablePath(executable, &size) || !realpath(executable, resolved)) {
        fputs("FL Transfer: could not locate the app bundle\n", stderr);
        return 1;
    }

    // The launcher lives in Contents/MacOS. Everything it loads is relative to Contents.
    char *end = strrchr(resolved, '/');
    if (end) {
        *end = '\0';
        end = strrchr(resolved, '/');
    }
    if (!end) {
        fputs("FL Transfer: missing app bundle directories\n", stderr);
        return 1;
    }
    *end = '\0';
    char home[PATH_MAX], script[PATH_MAX], tcl[PATH_MAX], tk[PATH_MAX];
    if (snprintf(home, sizeof home, "%s/Resources/python", resolved) >= sizeof home ||
        snprintf(script, sizeof script, "%s/Resources/packaging/app.py", resolved) >= sizeof script ||
        snprintf(tcl, sizeof tcl, "%s/lib/tcl9.0", home) >= sizeof tcl ||
        snprintf(tk, sizeof tk, "%s/lib/tk9.0", home) >= sizeof tk) {
        fputs("FL Transfer: app bundle path is too long\n", stderr);
        return 1;
    }
    setenv("TCL_LIBRARY", tcl, 1);
    setenv("TK_LIBRARY", tk, 1);

    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);
    config.parse_argv = 0;
    config.write_bytecode = 0;
    PyStatus status = PyConfig_SetBytesArgv(&config, argc, argv);
    if (!PyStatus_Exception(status)) {
        status = PyConfig_SetBytesString(&config, &config.home, home);
    }
    if (!PyStatus_Exception(status)) {
        status = PyConfig_SetBytesString(&config, &config.run_filename, script);
    }
    if (!PyStatus_Exception(status)) {
        status = Py_InitializeFromConfig(&config);
    }
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) {
        Py_ExitStatusException(status);
    }
    return Py_RunMain();
}
