#define _GNU_SOURCE
#include <link.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
#include <sys/mman.h>
#include <elf.h>
#include <dlfcn.h>
#include "dm.h"

struct dso {
    const char *name;
    ElfW(Addr) base;
    const ElfW(Phdr) *ph;
    int phnum;
};

static int phdr_cb(struct dl_phdr_info *info, size_t size, void *data) {
    struct dso *out = (struct dso *)data;
    const char *n = info->dlpi_name ? info->dlpi_name : "";
    const char *base = strrchr(n, '/');
    base = base ? base + 1 : n;
    if (strcmp(base, out->name) == 0) {
        out->base = info->dlpi_addr;
        out->ph = info->dlpi_phdr;
        out->phnum = info->dlpi_phnum;
        return 1;
    }
    return 0;
}

static int find_dso(const char *soname, struct dso *out) {
    memset(out, 0, sizeof(*out));
    out->name = soname;
    dl_iterate_phdr(phdr_cb, out);
    return out->ph != NULL;
}

int dm_wait_loaded(const char *soname, int timeout_ms) {
    struct dso d;
    for (int i = 0; i < timeout_ms / 50; i++) {
        if (find_dso(soname, &d)) return 1;
        usleep(50 * 1000);
    }
    return 0;
}

static void *sym_lookup(struct dso *d, const char *name) {
    const ElfW(Dyn) *dyn = NULL;
    for (int i = 0; i < d->phnum; i++)
        if (d->ph[i].p_type == PT_DYNAMIC) dyn = (const ElfW(Dyn) *)(d->base + d->ph[i].p_vaddr);
    if (!dyn) return NULL;
    const ElfW(Sym) *symtab = NULL; const char *strtab = NULL;
    for (const ElfW(Dyn) *x = dyn; x->d_tag != DT_NULL; x++) {
        if (x->d_tag == DT_SYMTAB) symtab = (const ElfW(Sym) *)(d->base + x->d_un.d_ptr);
        else if (x->d_tag == DT_STRTAB) strtab = (const char *)(d->base + x->d_un.d_ptr);
    }
    if (!symtab || !strtab) return NULL;
    size_t n = 0;
    for (const ElfW(Sym) *s = symtab; s->st_name || s->st_info; s++, n++)
        if (s->st_shndx != SHN_UNDEF && s->st_name && strcmp(strtab + s->st_name, name) == 0)
            return (void *)(d->base + s->st_value);
    (void)n;
    return NULL;
}

void *dm_dlsym_in(const char *soname, const char *name) {
    struct dso d;
    if (!find_dso(soname, &d)) return NULL;
    return sym_lookup(&d, name);
}

void *dm_patch_got(const char *soname, const char *name, void *repl) {
    struct dso d;
    if (!find_dso(soname, &d)) return NULL;
    const ElfW(Dyn) *dyn = NULL;
    for (int i = 0; i < d.phnum; i++)
        if (d.ph[i].p_type == PT_DYNAMIC) dyn = (const ElfW(Dyn) *)(d.base + d.ph[i].p_vaddr);
    if (!dyn) return NULL;
    const ElfW(Sym) *symtab = NULL; const char *strtab = NULL;
    const ElfW(Rela) *jmprel = NULL, *rela = NULL;
    size_t pltrelsz = 0, relasz = 0;
    for (const ElfW(Dyn) *x = dyn; x->d_tag != DT_NULL; x++) {
        switch (x->d_tag) {
            case DT_SYMTAB: symtab = (const ElfW(Sym) *)(d.base + x->d_un.d_ptr); break;
            case DT_STRTAB: strtab = (const char *)(d.base + x->d_un.d_ptr); break;
            case DT_JMPREL: jmprel = (const ElfW(Rela) *)(d.base + x->d_un.d_ptr); break;
            case DT_PLTRELSZ: pltrelsz = x->d_un.d_val; break;
            case DT_RELA: rela = (const ElfW(Rela) *)(d.base + x->d_un.d_ptr); break;
            case DT_RELASZ: relasz = x->d_un.d_val; break;
        }
    }
    if (!symtab || !strtab) return NULL;
    void *orig = NULL;
    size_t pagesz = (size_t)sysconf(_SC_PAGESIZE);
    /* .rela.plt 与 .rela.dyn 都扫一遍 */
    for (int pass = 0; pass < 2; pass++) {
        const ElfW(Rela) *rels = pass == 0 ? jmprel : rela;
        size_t count = pass == 0 ? pltrelsz / sizeof(ElfW(Rela)) : relasz / sizeof(ElfW(Rela));
        for (size_t i = 0; i < count && rels; i++) {
            unsigned type = ELF64_R_TYPE(rels[i].r_info);
            if (type != R_AARCH64_JUMP_SLOT && type != R_AARCH64_GLOB_DAT &&
                type != R_ARM_JUMP_SLOT && type != R_ARM_GLOB_DAT && type != R_ARM_ABS32 &&
                type != R_AARCH64_ABS64) continue;
            size_t symidx = ELF64_R_SYM(rels[i].r_info);
            const char *sname = strtab + symtab[symidx].st_name;
            if (strcmp(sname, name) != 0) continue;
            uintptr_t *slot = (uintptr_t *)(d.base + rels[i].r_offset);
            uintptr_t page = (uintptr_t)slot & ~(pagesz - 1);
            if (mprotect((void *)page, pagesz * 2, PROT_READ | PROT_WRITE) != 0) continue;
            if (!orig) orig = (void *)*slot;
            *slot = (uintptr_t)repl;
        }
    }
    return orig;
}
