/* Compile the private runtime manifest into this no-arguments executable.
 * No script name, Python options, search path or environment from a client. */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <errno.h>
#include <fts.h>
#include <openssl/evp.h>
#include <sys/stat.h>
#include <unistd.h>

#define BASE "/opt/ai-rss-filter"
#define IMAGE BASE "/owner/legacy-freeze-owner"
#define LIB BASE "/owner/runtime/lib/python3.11"

static int by_name(const FTSENT **a, const FTSENT **b) {
    return strcmp((*a)->fts_name, (*b)->fts_name);
}

static int protected_node(const struct stat *s) {
    return s->st_uid == 0 && !(s->st_mode & 0022);
}

static int hash_file(EVP_MD_CTX *ctx, const FTSENT *entry) {
    unsigned char digest[32], buf[65536];
    unsigned int n;
    FILE *f = fopen(entry->fts_accpath, "rb");
    if (!f) return 0;
    EVP_MD_CTX *inner = EVP_MD_CTX_new();
    int ok = inner && EVP_DigestInit_ex(inner, EVP_sha256(), NULL);
    size_t len;
    while (ok && (len = fread(buf, 1, sizeof(buf), f)) != 0)
        ok = EVP_DigestUpdate(inner, buf, len);
    ok = ok && !ferror(f) && EVP_DigestFinal_ex(inner, digest, &n) && n == 32;
    fclose(f);
    EVP_MD_CTX_free(inner);
    return ok && EVP_DigestUpdate(ctx, digest, sizeof(digest));
}

static int verified(void) {
    char *paths[] = { BASE "/source", BASE "/owner/runtime", BASE "/owner/deps", NULL };
    struct stat st;
    const char *parents[] = { "/opt", BASE, BASE "/owner", NULL };
    for (int i = 0; parents[i]; i++) {
        if (lstat(parents[i], &st) || !S_ISDIR(st.st_mode) || !protected_node(&st)) return 0;
    }
    if (lstat(IMAGE, &st) || !S_ISREG(st.st_mode) || !protected_node(&st) || st.st_nlink != 1) return 0;
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    FTS *tree = fts_open(paths, FTS_PHYSICAL | FTS_NOCHDIR, by_name);
    if (!ctx || !tree || !EVP_DigestInit_ex(ctx, EVP_sha256(), NULL)) return 0;
    for (;;) {
        errno = 0;
        FTSENT *entry = fts_read(tree);
        if (!entry) {
            if (errno) return 0;
            break;
        }
        if (entry->fts_info == FTS_DP) continue;
        if ((entry->fts_info != FTS_D && entry->fts_info != FTS_F)
            || !protected_node(entry->fts_statp)
            || !EVP_DigestUpdate(ctx, entry->fts_path, strlen(entry->fts_path) + 1)) return 0;
        if (entry->fts_info == FTS_F
            && (entry->fts_statp->st_nlink != 1 || !hash_file(ctx, entry))) return 0;
    }
    unsigned char digest[32];
    unsigned int n;
    char hex[65];
    if (fts_close(tree) || !EVP_DigestFinal_ex(ctx, digest, &n) || n != 32) return 0;
    EVP_MD_CTX_free(ctx);
    for (int i = 0; i < 32; i++) snprintf(hex + 2 * i, 3, "%02x", digest[i]);
    return !strcmp(hex, OWNER_MANIFEST);
}

#define CHECK(call) do { if (PyStatus_Exception(call)) return 71; } while (0)
int main(int argc, char **argv) {
    if (argc != 1 || strcmp(argv[0], IMAGE) || geteuid() || getppid() != 1 || !verified()) return 70;
    PyConfig c;
    PyConfig_InitIsolatedConfig(&c);
    c.site_import = c.write_bytecode = c.parse_argv = 0;
    c.module_search_paths_set = 1;
    CHECK(PyConfig_SetBytesArgv(&c, argc, argv));
    CHECK(PyConfig_SetBytesString(&c, &c.program_name, IMAGE));
    CHECK(PyConfig_SetBytesString(&c, &c.home, BASE "/owner/runtime"));
    CHECK(PyWideStringList_Append(&c.module_search_paths, L"" LIB));
    CHECK(PyWideStringList_Append(&c.module_search_paths, L"" LIB "/lib-dynload"));
    CHECK(PyWideStringList_Append(&c.module_search_paths, L"" BASE "/owner/deps"));
    CHECK(PyWideStringList_Append(&c.module_search_paths, L"" BASE "/source"));
    CHECK(Py_InitializeFromConfig(&c));
    PyConfig_Clear(&c);
    int rc = PyRun_SimpleString("import psycopg\nfrom scripts.legacy_freeze_owner import main\nmain()\n");
    return Py_FinalizeEx() < 0 || rc ? 72 : 0;
}
