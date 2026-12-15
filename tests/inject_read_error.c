#define _GNU_SOURCE
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <sys/types.h>

static ssize_t failDuringRaster(void *cookie, char *buffer, size_t size)
{
    static const char image[] = "P6\n1 1\n255\n\x00";
    size_t *offset = cookie;
    size_t remaining = sizeof(image) - 1 - *offset;

    if (remaining == 0) {
        errno = EIO;
        return -1;
    }
    if (size > remaining)
        size = remaining;
    memcpy(buffer, image + *offset, size);
    *offset += size;
    return (ssize_t)size;
}

FILE *__real_fopen(const char *filename, const char *mode);

FILE *__wrap_fopen(const char *filename, const char *mode)
{
    if (strcmp(filename, "simulated-read-error") == 0) {
        static size_t offset;
        cookie_io_functions_t functions = { .read = failDuringRaster };
        return fopencookie(&offset, "r", functions);
    }
    return __real_fopen(filename, mode);
}
