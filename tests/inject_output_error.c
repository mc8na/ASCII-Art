#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int __real_rename(const char *oldPath, const char *newPath);
int __real_fputc(int c, FILE *stream);

int __wrap_rename(const char *oldPath, const char *newPath)
{
    const char *failure = getenv("PPM_TEST_FAIL");
    if (failure && strcmp(failure, "rename") == 0) {
        errno = EIO;
        return -1;
    }
    return __real_rename(oldPath, newPath);
}

int __wrap_fputc(int c, FILE *stream)
{
    static int calls;
    const char *failure = getenv("PPM_TEST_FAIL");
    if (failure && strcmp(failure, "write") == 0 && calls++ == 1) {
        errno = EIO;
        return EOF;
    }
    return __real_fputc(c, stream);
}
