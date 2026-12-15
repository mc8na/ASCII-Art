#define _POSIX_C_SOURCE 200809L
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static const char characters[] = "`.-:|+x=X#@";

typedef enum {
    READ_OK,
    READ_INVALID,
    READ_TRUNCATED
} ReadResult;

typedef struct {
    size_t width, height, maxValue;
    uint32_t minLuminance, maxLuminance;
    struct stat inputStat;
    FILE *luminance;
} Image;

static ReadResult readHeaderNumber(FILE *fp, size_t *value)
{
    int c;
    size_t result = 0;

    for (;;) {
        c = getc(fp);
        if (c == '#') {
            do {
                c = getc(fp);
            } while (c != EOF && c != '\n' && c != '\r');
            if (c == EOF)
                return READ_TRUNCATED;
        } else if (c == EOF) {
            return READ_TRUNCATED;
        } else if (!isspace((unsigned char)c)) {
            break;
        }
    }

    if (!isdigit((unsigned char)c))
        return READ_INVALID;
    do {
        size_t digit = (size_t)(c - '0');
        if (result > (SIZE_MAX - digit) / 10)
            return READ_INVALID;
        result = result * 10 + digit;
        c = getc(fp);
    } while (c != EOF && isdigit((unsigned char)c));

    if (c == EOF)
        return READ_TRUNCATED;
    if (!isspace((unsigned char)c) && c != '#')
        return READ_INVALID;
    ungetc(c, fp);
    *value = result;
    return READ_OK;
}

static bool readRasterSeparator(FILE *fp)
{
    int c = getc(fp);
    if (c == '#') {
        do {
            c = getc(fp);
        } while (c != EOF && c != '\n' && c != '\r');
    }
    return c != EOF && isspace((unsigned char)c);
}

static ReadResult readSample(FILE *fp, size_t maxValue, uint16_t *value)
{
    int first = getc(fp);
    if (first == EOF)
        return READ_TRUNCATED;
    unsigned int sample = (unsigned int)first;
    if (maxValue >= 256) {
        int second = getc(fp);
        if (second == EOF)
            return READ_TRUNCATED;
        sample = (sample << 8) | (unsigned int)second;
    }
    if (sample > maxValue)
        return READ_INVALID;
    *value = (uint16_t)sample;
    return READ_OK;
}

static void reportImageReadError(FILE *fp, const char *filename, const char *message)
{
    if (ferror(fp))
        fprintf(stderr, "Error reading image '%s'\n", filename);
    else
        fprintf(stderr, "%s '%s'\n", message, filename);
}

static bool readImage(const char *filename, Image *img)
{
    FILE *fp = fopen(filename, "rb");
    ReadResult result;
    int c;
    bool success = false;
    if (!fp) {
        fprintf(stderr, "Unable to open file '%s'\n", filename);
        return false;
    }

    if (getc(fp) != 'P' || getc(fp) != '6') {
        reportImageReadError(fp, filename, "Invalid image format (must be 'P6') in");
        goto done;
    }
    c = getc(fp);
    if (c == EOF || (!isspace((unsigned char)c) && c != '#')) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto done;
    }
    ungetc(c, fp);
    result = readHeaderNumber(fp, &img->width);
    if (result == READ_OK)
        result = readHeaderNumber(fp, &img->height);
    if (result == READ_TRUNCATED) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto done;
    }
    if (result != READ_OK || img->width == 0 || img->height == 0 ||
        img->width > SIZE_MAX / img->height ||
        img->width * img->height > SIZE_MAX / sizeof(uint32_t)) {
        reportImageReadError(fp, filename, "Invalid image size in");
        goto done;
    }
    result = readHeaderNumber(fp, &img->maxValue);
    if (result == READ_TRUNCATED) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto done;
    }
    if (result != READ_OK || img->maxValue == 0 || img->maxValue > 65535) {
        reportImageReadError(fp, filename, "Invalid rgb component in");
        goto done;
    }
    if (!readRasterSeparator(fp)) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto done;
    }

    img->luminance = tmpfile();
    if (!img->luminance) {
        fprintf(stderr, "Unable to create temporary image data: %s\n", strerror(errno));
        goto done;
    }
    img->minLuminance = UINT32_MAX;
    img->maxLuminance = 0;
    for (size_t i = 0; i < img->width * img->height; ++i) {
        uint16_t samples[3];
        for (size_t channel = 0; channel < 3; ++channel) {
            result = readSample(fp, img->maxValue, &samples[channel]);
            if (result != READ_OK) {
                reportImageReadError(fp, filename, result == READ_INVALID ?
                                     "Invalid pixel value in" : "Error loading image");
                goto done;
            }
        }
        uint32_t luminance = 299u * (uint32_t)samples[0] +
                             587u * (uint32_t)samples[1] +
                             114u * (uint32_t)samples[2];
        if (luminance < img->minLuminance)
            img->minLuminance = luminance;
        if (luminance > img->maxLuminance)
            img->maxLuminance = luminance;
        if (fwrite(&luminance, sizeof(luminance), 1, img->luminance) != 1) {
            fprintf(stderr, "Error writing temporary image data\n");
            goto done;
        }
    }
    if (fstat(fileno(fp), &img->inputStat) != 0) {
        fprintf(stderr, "Unable to inspect input file '%s': %s\n", filename, strerror(errno));
        goto done;
    }
    if (fseek(img->luminance, 0, SEEK_SET) != 0) {
        fprintf(stderr, "Error seeking temporary image data\n");
        goto done;
    }
    success = true;

done:
    if (fclose(fp) != 0) {
        fprintf(stderr, "Error closing input file '%s'\n", filename);
        success = false;
    }
    return success;
}

static bool sameFile(const struct stat *a, const struct stat *b)
{
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

static bool writePixels(FILE *fp, const char *filename, const Image *img, bool contrast)
{
    uint32_t low = 0;
    uint32_t high = (uint32_t)img->maxValue * 1000u;
    if (contrast && img->minLuminance != img->maxLuminance) {
        low = img->minLuminance;
        high = img->maxLuminance;
    }
    for (size_t y = 0; y < img->height; ++y) {
        for (size_t x = 0; x < img->width; ++x) {
            uint32_t luminance;
            if (fread(&luminance, sizeof(luminance), 1, img->luminance) != 1) {
                fprintf(stderr, "Error reading temporary image data\n");
                return false;
            }
            size_t index = 10u - (size_t)(10ull * (luminance - low) / (high - low));
            if (fputc(characters[index], fp) == EOF) {
                fprintf(stderr, "Error writing output file '%s'\n", filename);
                return false;
            }
        }
        if (fputc('\n', fp) == EOF) {
            fprintf(stderr, "Error writing output file '%s'\n", filename);
            return false;
        }
    }
    return true;
}

static bool writeImage(const char *filename, Image *img, bool contrast)
{
    struct stat outputStat;
    bool exists = lstat(filename, &outputStat) == 0;
    bool atomic = true;
    FILE *fp = NULL;
    char *temporary = NULL;
    mode_t mode = 0;
    bool success = false;

    if (!exists && errno != ENOENT) {
        fprintf(stderr, "Unable to inspect output file '%s': %s\n", filename, strerror(errno));
        return false;
    }
    if (exists && S_ISLNK(outputStat.st_mode)) {
        fprintf(stderr, "Output file '%s' must not be a symbolic link\n", filename);
        return false;
    }
    if (exists && sameFile(&img->inputStat, &outputStat)) {
        fprintf(stderr, "Input and output must not be the same file\n");
        return false;
    }
    if (exists && !S_ISREG(outputStat.st_mode)) {
        if (!S_ISCHR(outputStat.st_mode) && !S_ISFIFO(outputStat.st_mode)) {
            fprintf(stderr, "Unable to open output file '%s'\n", filename);
            return false;
        }
        atomic = false;
        int fd = open(filename, O_WRONLY | O_NOFOLLOW);
        if (fd < 0) {
            fprintf(stderr, "Unable to open output file '%s': %s\n", filename, strerror(errno));
            return false;
        }
        struct stat opened;
        if (fstat(fd, &opened) != 0 || sameFile(&img->inputStat, &opened) ||
            (!S_ISCHR(opened.st_mode) && !S_ISFIFO(opened.st_mode))) {
            fprintf(stderr, "Invalid output file '%s'\n", filename);
            if (close(fd) != 0)
                fprintf(stderr, "Error closing output file '%s'\n", filename);
            return false;
        }
        if (S_ISFIFO(opened.st_mode) && signal(SIGPIPE, SIG_IGN) == SIG_ERR) {
            fprintf(stderr, "Unable to configure FIFO output '%s'\n", filename);
            if (close(fd) != 0)
                fprintf(stderr, "Error closing output file '%s'\n", filename);
            return false;
        }
        fp = fdopen(fd, "wb");
        if (!fp) {
            fprintf(stderr, "Unable to open output file '%s': %s\n", filename, strerror(errno));
            if (close(fd) != 0)
                fprintf(stderr, "Error closing output file '%s'\n", filename);
            return false;
        }
    } else {
        const char *slash = strrchr(filename, '/');
        size_t length = slash ? (size_t)(slash - filename) + 1 : 0;
        if (length > SIZE_MAX - sizeof(".ppm-tmp-XXXXXX")) {
            fprintf(stderr, "Output filename is too long\n");
            return false;
        }
        temporary = malloc(length + sizeof(".ppm-tmp-XXXXXX"));
        if (!temporary) {
            fprintf(stderr, "Unable to allocate memory\n");
            return false;
        }
        memcpy(temporary, filename, length);
        memcpy(temporary + length, ".ppm-tmp-XXXXXX", sizeof(".ppm-tmp-XXXXXX"));
        int fd = mkstemp(temporary);
        if (fd < 0) {
            fprintf(stderr, "Unable to open output file '%s': %s\n", filename, strerror(errno));
            free(temporary);
            return false;
        }
        mode_t mask = umask(0);
        umask(mask);
        mode = exists ? outputStat.st_mode & 0777 : 0666 & ~mask;
        fp = fdopen(fd, "wb");
        if (!fp) {
            fprintf(stderr, "Unable to open output file '%s': %s\n", filename, strerror(errno));
            if (close(fd) != 0)
                fprintf(stderr, "Error closing output file '%s'\n", filename);
            goto cleanup;
        }
    }

    success = writePixels(fp, filename, img, contrast);
    if (fclose(img->luminance) != 0) {
        fprintf(stderr, "Error closing temporary image data\n");
        success = false;
    }
    img->luminance = NULL;
    if (success && atomic && fflush(fp) != 0) {
        fprintf(stderr, "Error writing output file '%s'\n", filename);
        success = false;
    }
    if (success && atomic && fchmod(fileno(fp), mode) != 0) {
        fprintf(stderr, "Unable to set output permissions for '%s': %s\n", filename, strerror(errno));
        success = false;
    }
    if (fclose(fp) != 0) {
        fprintf(stderr, "Error closing output file '%s'\n", filename);
        success = false;
    }
    if (success && atomic && rename(temporary, filename) != 0) {
        fprintf(stderr, "Unable to replace output file '%s': %s\n", filename, strerror(errno));
        success = false;
    }

cleanup:
    if (temporary) {
        if (!success && unlink(temporary) != 0)
            fprintf(stderr, "Unable to remove temporary output '%s': %s\n", temporary, strerror(errno));
        free(temporary);
    }
    return success;
}

int main(int argc, char *argv[])
{
    if (argc != 4) {
        fprintf(stderr, "Usage: %s <input_ppm_file> <output_txt_file> <0/1>\n", argv[0]);
        return 1;
    }
    if (strcmp(argv[3], "0") != 0 && strcmp(argv[3], "1") != 0) {
        fprintf(stderr, "Error: contrast_flag must be 0 or 1\n");
        return 1;
    }

    Image img = {0};
    bool success = readImage(argv[1], &img);
    if (success)
        success = writeImage(argv[2], &img, argv[3][0] == '1');
    if (img.luminance && fclose(img.luminance) != 0) {
        fprintf(stderr, "Error closing temporary image data\n");
        success = false;
    }
    return success ? 0 : 1;
}
