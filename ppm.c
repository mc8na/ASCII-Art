#define _POSIX_C_SOURCE 200809L
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <float.h>
#include <inttypes.h>
#include <setjmp.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include <jpeglib.h>
#include <png.h>
#include <webp/decode.h>

#include "character_palette.h"

#define PRINTABLE_ASCII_COUNT 95u

static const char legacyCharacters[] = "`.-:|+x=X#@";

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
    FILE *rgb;
    bool colorAware;
} Image;

typedef struct {
    CharacterPaletteEntry measured[PRINTABLE_ASCII_COUNT];
    CharacterPaletteEntry balanced[PRINTABLE_ASCII_COUNT];
    size_t measuredCount, balancedCount;
    long double advance, leading;
} PaletteProfile;

typedef struct {
    uint32_t low, high, minDarkness, maxDarkness;
} ToneMapping;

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

static bool startImage(Image *img)
{
    if (!img->width || !img->height || img->width > SIZE_MAX / img->height ||
        img->width * img->height > SIZE_MAX / sizeof(uint32_t)) {
        fprintf(stderr, "Invalid image size\n");
        return false;
    }
    img->luminance = tmpfile();
    if (!img->luminance) {
        fprintf(stderr, "Unable to create temporary image data: %s\n", strerror(errno));
        return false;
    }
    if (img->colorAware) {
        img->rgb = tmpfile();
        if (!img->rgb) {
            fprintf(stderr, "Unable to create temporary color data: %s\n", strerror(errno));
            return false;
        }
    }
    img->minLuminance = UINT32_MAX;
    img->maxLuminance = 0;
    return true;
}

static bool stagePixel(Image *img, uint32_t r, uint32_t g, uint32_t b)
{
    uint32_t luminance = 299u * r + 587u * g + 114u * b;
    if (luminance < img->minLuminance)
        img->minLuminance = luminance;
    if (luminance > img->maxLuminance)
        img->maxLuminance = luminance;
    if (fwrite(&luminance, sizeof(luminance), 1, img->luminance) != 1) {
        fprintf(stderr, "Error writing temporary image data\n");
        return false;
    }
    if (img->colorAware) {
        uint16_t rgb[3] = {(uint16_t)r, (uint16_t)g, (uint16_t)b};
        if (fwrite(rgb, sizeof(rgb), 1, img->rgb) != 1) {
            fprintf(stderr, "Error writing temporary color data\n");
            return false;
        }
    }
    return true;
}

static bool readPPM(FILE *fp, const char *filename, Image *img)
{
    ReadResult result;
    int c;
    if (getc(fp) != 'P' || getc(fp) != '6') {
        reportImageReadError(fp, filename, "Invalid image format (must be 'P6') in");
        return false;
    }
    c = getc(fp);
    if (c == EOF || (!isspace((unsigned char)c) && c != '#')) {
        reportImageReadError(fp, filename, "Invalid image header in");
        return false;
    }
    ungetc(c, fp);
    result = readHeaderNumber(fp, &img->width);
    if (result == READ_OK)
        result = readHeaderNumber(fp, &img->height);
    if (result == READ_TRUNCATED) {
        reportImageReadError(fp, filename, "Invalid image header in");
        return false;
    }
    if (result != READ_OK || img->width == 0 || img->height == 0 ||
        img->width > SIZE_MAX / img->height ||
        img->width * img->height > SIZE_MAX / sizeof(uint32_t)) {
        reportImageReadError(fp, filename, "Invalid image size in");
        return false;
    }
    result = readHeaderNumber(fp, &img->maxValue);
    if (result == READ_TRUNCATED) {
        reportImageReadError(fp, filename, "Invalid image header in");
        return false;
    }
    if (result != READ_OK || img->maxValue == 0 || img->maxValue > 65535) {
        reportImageReadError(fp, filename, "Invalid rgb component in");
        return false;
    }
    if (!readRasterSeparator(fp)) {
        reportImageReadError(fp, filename, "Invalid image header in");
        return false;
    }

    if (!startImage(img))
        return false;
    for (size_t i = 0; i < img->width * img->height; ++i) {
        uint16_t samples[3];
        for (size_t channel = 0; channel < 3; ++channel) {
            result = readSample(fp, img->maxValue, &samples[channel]);
            if (result != READ_OK) {
                reportImageReadError(fp, filename, result == READ_INVALID ?
                                     "Invalid pixel value in" : "Error loading image");
                return false;
            }
        }
        if (!stagePixel(img, samples[0], samples[1], samples[2]))
            return false;
    }
    return true;
}

typedef bool (*Decoder)(FILE *, const char *, Image *);

static bool readPNG(FILE *fp, const char *filename, Image *img);
static bool readJPEG(FILE *fp, const char *filename, Image *img);
static bool readWebP(FILE *fp, const char *filename, Image *img);

static bool readImage(const char *filename, Image *img)
{
    static const struct { int first; Decoder decode; } decoders[] = {
        { 'P', readPPM }, { 0x89, readPNG }, { 0xff, readJPEG }, { 'R', readWebP }
    };
    FILE *fp = fopen(filename, "rb");
    bool success = false;
    if (!fp) {
        fprintf(stderr, "Unable to open file '%s'\n", filename);
        return false;
    }
    int first = getc(fp);
    if (first != EOF && ungetc(first, fp) != EOF) {
        for (size_t i = 0; i < sizeof(decoders) / sizeof(decoders[0]); ++i) {
            if (first == decoders[i].first) {
                success = decoders[i].decode(fp, filename, img);
                goto decoded;
            }
        }
    }
    reportImageReadError(fp, filename, "Invalid image format in");
decoded:
    if (!success)
        goto done;
    success = false;
    if (fstat(fileno(fp), &img->inputStat) != 0) {
        fprintf(stderr, "Unable to inspect input file '%s': %s\n", filename, strerror(errno));
        goto done;
    }
    if (fseek(img->luminance, 0, SEEK_SET) != 0) {
        fprintf(stderr, "Error seeking temporary image data\n");
        goto done;
    }
    if (img->rgb && fseek(img->rgb, 0, SEEK_SET) != 0) {
        fprintf(stderr, "Error seeking temporary color data\n");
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

typedef struct {
    png_structp png;
    png_infop info;
    FILE *raster;
    unsigned char *row;
} PNGState;

static void pngFailure(png_structp png, png_const_charp message)
{
    fprintf(stderr, "PNG decode error: %s\n", message);
    png_longjmp(png, 1);
}

static bool readPNG(FILE *fp, const char *filename, Image *img)
{
    (void)filename;
    PNGState *state = calloc(1, sizeof(*state));
    volatile bool success = false;
    if (!state) {
        fprintf(stderr, "Unable to allocate memory for PNG decoder\n");
        return false;
    }
    state->png = png_create_read_struct(PNG_LIBPNG_VER_STRING, NULL, pngFailure, pngFailure);
    if (!state->png)
        goto cleanup;
    if (setjmp(png_jmpbuf(state->png)))
        goto cleanup;
    state->info = png_create_info_struct(state->png);
    if (!state->info)
        png_error(state->png, "Unable to allocate PNG metadata");
    png_init_io(state->png, fp);
    png_read_info(state->png, state->info);
    img->width = png_get_image_width(state->png, state->info);
    img->height = png_get_image_height(state->png, state->info);
    int depth = png_get_bit_depth(state->png, state->info);
    int color = png_get_color_type(state->png, state->info);
    img->maxValue = depth == 16 ? 65535 : 255;
    if (color == PNG_COLOR_TYPE_PALETTE)
        png_set_palette_to_rgb(state->png);
    if (color == PNG_COLOR_TYPE_GRAY && depth < 8)
        png_set_expand_gray_1_2_4_to_8(state->png);
    if (png_get_valid(state->png, state->info, PNG_INFO_tRNS))
        png_set_tRNS_to_alpha(state->png);
    if (color == PNG_COLOR_TYPE_GRAY || color == PNG_COLOR_TYPE_GRAY_ALPHA)
        png_set_gray_to_rgb(state->png);
    if (!(color & PNG_COLOR_MASK_ALPHA) &&
        !png_get_valid(state->png, state->info, PNG_INFO_tRNS))
        png_set_add_alpha(state->png, (png_uint_32)img->maxValue, PNG_FILLER_AFTER);
    int passes = png_set_interlace_handling(state->png);
    png_read_update_info(state->png, state->info);
    size_t rowbytes = png_get_rowbytes(state->png, state->info);
    size_t pixelbytes = depth == 16 ? 8 : 4;
    if (!rowbytes || img->width > SIZE_MAX / pixelbytes ||
        rowbytes != img->width * pixelbytes || img->height > INT64_MAX / rowbytes) {
        fprintf(stderr, "Invalid PNG image size\n");
        goto cleanup;
    }
    if (!startImage(img))
        goto cleanup;
    state->row = calloc(1, rowbytes);
    if (!state->row) {
        fprintf(stderr, "Unable to allocate memory for PNG row\n");
        goto cleanup;
    }
    if (passes > 1 && !(state->raster = tmpfile())) {
        fprintf(stderr, "Unable to create temporary PNG raster: %s\n", strerror(errno));
        goto cleanup;
    }
    for (int pass = 0; pass < passes; ++pass) {
        for (size_t y = 0; y < img->height; ++y) {
            if (passes > 1 && pass > 0) {
                if (fseeko(state->raster, (off_t)(y * rowbytes), SEEK_SET) ||
                    fread(state->row, 1, rowbytes, state->raster) != rowbytes) {
                    fprintf(stderr, "Error reading temporary PNG raster\n");
                    goto cleanup;
                }
            }
            png_read_row(state->png, state->row, NULL);
            if (pass + 1 < passes) {
                if (fseeko(state->raster, (off_t)(y * rowbytes), SEEK_SET) ||
                    fwrite(state->row, 1, rowbytes, state->raster) != rowbytes) {
                    fprintf(stderr, "Error writing temporary PNG raster\n");
                    goto cleanup;
                }
            } else {
                for (size_t x = 0; x < img->width; ++x) {
                    uint32_t samples[4];
                    for (size_t c = 0; c < 4; ++c) {
                        size_t offset = x * pixelbytes + c * (pixelbytes / 4);
                        samples[c] = pixelbytes == 8 ?
                            ((uint32_t)state->row[offset] << 8) | state->row[offset + 1] :
                            state->row[offset];
                    }
                    for (size_t c = 0; c < 3; ++c)
                        samples[c] = (samples[c] * samples[3] +
                                      (uint32_t)img->maxValue * ((uint32_t)img->maxValue - samples[3]) +
                                      (uint32_t)img->maxValue / 2) / (uint32_t)img->maxValue;
                    if (!stagePixel(img, samples[0], samples[1], samples[2]))
                        goto cleanup;
                }
            }
        }
    }
    png_read_end(state->png, state->info);
    success = true;
cleanup:
    if (!state->png)
        fprintf(stderr, "Unable to allocate PNG decoder\n");
    if (state->raster && fclose(state->raster) != 0) {
        fprintf(stderr, "Error closing temporary PNG raster\n");
        success = false;
    }
    free(state->row);
    if (state->png)
        png_destroy_read_struct(&state->png, &state->info, NULL);
    free(state);
    return success;
}

typedef struct {
    struct jpeg_error_mgr base;
    jmp_buf jump;
} JPEGError;

typedef struct {
    struct jpeg_decompress_struct jpeg;
    JPEGError error;
    bool created;
} JPEGState;

static void jpegFailure(j_common_ptr jpeg)
{
    JPEGError *error = (JPEGError *)jpeg->err;
    (*jpeg->err->output_message)(jpeg);
    longjmp(error->jump, 1);
}

static void jpegMessage(j_common_ptr jpeg, int level)
{
    if (level < 0)
        jpegFailure(jpeg);
}

static bool readJPEG(FILE *fp, const char *filename, Image *img)
{
    (void)filename;
    JPEGState *state = calloc(1, sizeof(*state));
    volatile bool success = false;
    if (!state) {
        fprintf(stderr, "Unable to allocate memory for JPEG decoder\n");
        return false;
    }
    state->jpeg.err = jpeg_std_error(&state->error.base);
    state->error.base.error_exit = jpegFailure;
    state->error.base.emit_message = jpegMessage;
    if (setjmp(state->error.jump))
        goto cleanup;
    state->created = true;
    jpeg_create_decompress(&state->jpeg);
    jpeg_stdio_src(&state->jpeg, fp);
    jpeg_read_header(&state->jpeg, TRUE);
    bool cmyk = state->jpeg.jpeg_color_space == JCS_CMYK ||
                state->jpeg.jpeg_color_space == JCS_YCCK;
    state->jpeg.out_color_space = cmyk ? JCS_CMYK : JCS_RGB;
    img->width = state->jpeg.image_width;
    img->height = state->jpeg.image_height;
    img->maxValue = 255;
    if (!startImage(img))
        goto cleanup;
    jpeg_start_decompress(&state->jpeg);
    size_t components = cmyk ? 4 : 3;
    if (img->width > SIZE_MAX / components || img->width * components > UINT32_MAX) {
        fprintf(stderr, "Invalid JPEG row size\n");
        goto cleanup;
    }
    JSAMPARRAY row = (*state->jpeg.mem->alloc_sarray)
        ((j_common_ptr)&state->jpeg, JPOOL_IMAGE, (JDIMENSION)(img->width * components), 1);
    while (state->jpeg.output_scanline < state->jpeg.output_height) {
        if (jpeg_read_scanlines(&state->jpeg, row, 1) != 1) {
            fprintf(stderr, "Error reading JPEG scanline\n");
            goto cleanup;
        }
        for (size_t x = 0; x < img->width; ++x) {
            unsigned char *p = row[0] + x * components;
            uint32_t rgb[3];
            for (size_t c = 0; c < 3; ++c) {
                if (!cmyk)
                    rgb[c] = p[c];
                else if (state->jpeg.saw_Adobe_marker)
                    rgb[c] = ((uint32_t)p[c] * p[3] + 127) / 255;
                else
                    rgb[c] = ((uint32_t)(255 - p[c]) * (255 - p[3]) + 127) / 255;
            }
            if (!stagePixel(img, rgb[0], rgb[1], rgb[2]))
                goto cleanup;
        }
    }
    jpeg_finish_decompress(&state->jpeg);
    success = true;
cleanup:
    if (state->created)
        jpeg_destroy_decompress(&state->jpeg);
    free(state);
    return success;
}

static bool readWebP(FILE *fp, const char *filename, Image *img)
{
    unsigned char chunk[8192];
    unsigned char *encoded = NULL;
    size_t size = 0, capacity = 0;
    unsigned char *rgba = NULL;
    bool success = false;

    for (;;) {
        size_t count = fread(chunk, 1, sizeof(chunk), fp);
        if (count) {
            if (count > SIZE_MAX - size) {
                fprintf(stderr, "WebP image is too large in '%s'\n", filename);
                goto cleanup;
            }
            size_t required = size + count;
            if (required > capacity) {
                size_t next = capacity ? capacity : sizeof(chunk);
                while (next < required) {
                    if (next > SIZE_MAX / 2) {
                        next = required;
                        break;
                    }
                    next *= 2;
                }
                unsigned char *larger = realloc(encoded, next);
                if (!larger) {
                    fprintf(stderr, "Unable to allocate memory for WebP image\n");
                    goto cleanup;
                }
                encoded = larger;
                capacity = next;
            }
            memcpy(encoded + size, chunk, count);
            size = required;
        }
        if (count < sizeof(chunk)) {
            if (ferror(fp)) {
                reportImageReadError(fp, filename, "Error reading image");
                goto cleanup;
            }
            if (feof(fp))
                break;
            if (!count) {
                fprintf(stderr, "Error reading image '%s'\n", filename);
                goto cleanup;
            }
        }
    }

    WebPBitstreamFeatures features;
    VP8StatusCode status = WebPGetFeatures(encoded, size, &features);
    if (status != VP8_STATUS_OK) {
        fprintf(stderr, "Invalid WebP image in '%s'\n", filename);
        goto cleanup;
    }
    if (features.has_animation) {
        fprintf(stderr, "Animated WebP images are not supported: '%s'\n", filename);
        goto cleanup;
    }
    if (features.width <= 0 || features.height <= 0) {
        fprintf(stderr, "Invalid WebP image size in '%s'\n", filename);
        goto cleanup;
    }
    img->width = (size_t)features.width;
    img->height = (size_t)features.height;
    img->maxValue = 255;
    if (!startImage(img))
        goto cleanup;

    int decodedWidth, decodedHeight;
    rgba = WebPDecodeRGBA(encoded, size, &decodedWidth, &decodedHeight);
    if (!rgba || decodedWidth != features.width || decodedHeight != features.height) {
        fprintf(stderr, "Unable to decode WebP image '%s'\n", filename);
        goto cleanup;
    }
    for (size_t i = 0; i < img->width * img->height; ++i) {
        const unsigned char *pixel = rgba + i * 4;
        uint32_t alpha = pixel[3];
        uint32_t red = ((uint32_t)pixel[0] * alpha + 255u * (255u - alpha) + 127u) / 255u;
        uint32_t green = ((uint32_t)pixel[1] * alpha + 255u * (255u - alpha) + 127u) / 255u;
        uint32_t blue = ((uint32_t)pixel[2] * alpha + 255u * (255u - alpha) + 127u) / 255u;
        if (!stagePixel(img, red, green, blue))
            goto cleanup;
    }
    success = true;

cleanup:
    if (rgba)
        WebPFree(rgba);
    free(encoded);
    return success;
}

static bool sameFile(const struct stat *a, const struct stat *b)
{
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

static unsigned char selectMeasuredCharacter(uint32_t darkness,
                                             const CharacterPaletteEntry *palette,
                                             size_t paletteCount)
{
    size_t nearest = 0;
    uint32_t nearestDistance = UINT32_MAX;
    for (size_t i = 0; i < paletteCount; ++i) {
        uint32_t distance = palette[i].darkness > darkness ?
                            palette[i].darkness - darkness :
                            darkness - palette[i].darkness;
        if (distance < nearestDistance) {
            nearest = i;
            nearestDistance = distance;
        }
    }
    return palette[nearest].character;
}

static ToneMapping toneMapping(const Image *img, bool contrast, bool paletteRange,
                               const CharacterPaletteEntry *palette, size_t paletteCount)
{
    ToneMapping tone = {0, (uint32_t)img->maxValue * 1000u,
                        0, CHARACTER_PALETTE_MAX_DARKNESS};
    if ((contrast || paletteRange) && img->minLuminance != img->maxLuminance) {
        tone.low = img->minLuminance;
        tone.high = img->maxLuminance;
        if (paletteRange) {
            tone.minDarkness = CHARACTER_PALETTE_MAX_DARKNESS;
            tone.maxDarkness = 0;
            for (size_t i = 0; i < paletteCount; ++i) {
                if (palette[i].darkness < tone.minDarkness)
                    tone.minDarkness = palette[i].darkness;
                if (palette[i].darkness > tone.maxDarkness)
                    tone.maxDarkness = palette[i].darkness;
            }
        }
    }
    return tone;
}

static unsigned char selectCharacter(uint32_t luminance, const ToneMapping *tone,
                                     const CharacterPaletteEntry *palette, size_t paletteCount)
{
    uint32_t darkness = tone->minDarkness +
        (uint32_t)(((uint64_t)(tone->high - luminance) *
                    (tone->maxDarkness - tone->minDarkness) +
                    (tone->high - tone->low) / 2) / (tone->high - tone->low));
    return selectMeasuredCharacter(darkness, palette, paletteCount);
}

static bool writeLegacyPixels(FILE *fp, const char *filename, const Image *img,
                              const ToneMapping *tone, bool legacyPalette,
                              const CharacterPaletteEntry *palette, size_t paletteCount,
                              const unsigned char *inverted)
{
    for (size_t y = 0; y < img->height; ++y) {
        for (size_t x = 0; x < img->width; ++x) {
            uint32_t luminance;
            if (fread(&luminance, sizeof(luminance), 1, img->luminance) != 1) {
                fprintf(stderr, "Error reading temporary image data\n");
                return false;
            }
            unsigned char character;
            if (legacyPalette) {
                size_t index = 10u - (size_t)(10ull * (luminance - tone->low) /
                                               (tone->high - tone->low));
                character = (unsigned char)legacyCharacters[index];
            } else {
                character = selectCharacter(luminance, tone, palette, paletteCount);
            }
            if (inverted)
                character = inverted[character];
            if (fputc(character, fp) == EOF) {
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

static bool readBlockRow(Image *img, size_t block, size_t columns,
                         size_t blockRow, long double *row)
{
    memset(row, 0, columns * sizeof(*row));
    size_t first = blockRow * block;
    size_t rows = img->height - first < block ? img->height - first : block;
    for (size_t y = 0; y < rows; ++y) {
        for (size_t x = 0; x < img->width; ++x) {
            uint32_t luminance;
            if (fread(&luminance, sizeof(luminance), 1, img->luminance) != 1) {
                fprintf(stderr, "Error reading temporary image data\n");
                return false;
            }
            row[x / block] += luminance;
        }
    }
    for (size_t x = 0; x < columns; ++x) {
        size_t firstColumn = x * block;
        size_t width = img->width - firstColumn < block ? img->width - firstColumn : block;
        row[x] /= (long double)rows * width;
    }
    return true;
}

static bool scaledDimensions(size_t width, size_t height, size_t block,
                             long double rowRatio, size_t *columns, size_t *rows)
{
    if (!width || !height || !block || !(rowRatio > 0) || rowRatio > 2)
        return false;
    *columns = 1 + (width - 1) / block;
    size_t blockRows = 1 + (height - 1) / block;
    long double scaledRows = (long double)blockRows * rowRatio + 0.5L;
    if (scaledRows > (long double)SIZE_MAX)
        return false;
    *rows = (size_t)scaledRows;
    if (!*rows)
        *rows = 1;
    return true;
}

static bool readColorBlockRow(Image *img, size_t block, size_t columns,
                              size_t blockRow, long double *row)
{
    memset(row, 0, columns * 3 * sizeof(*row));
    size_t first = blockRow * block;
    size_t rows = img->height - first < block ? img->height - first : block;
    for (size_t y = 0; y < rows; ++y) {
        for (size_t x = 0; x < img->width; ++x) {
            uint16_t rgb[3];
            if (fread(rgb, sizeof(rgb), 1, img->rgb) != 1) {
                fprintf(stderr, "Error reading temporary color data\n");
                return false;
            }
            for (size_t channel = 0; channel < 3; ++channel)
                row[3 * (x / block) + channel] += rgb[channel];
        }
    }
    for (size_t x = 0; x < columns; ++x) {
        size_t firstColumn = x * block;
        size_t width = img->width - firstColumn < block ? img->width - firstColumn : block;
        for (size_t channel = 0; channel < 3; ++channel)
            row[3 * x + channel] /= (long double)rows * width * img->maxValue;
    }
    return true;
}

static long double colorError(const long double *target, uint32_t darkness,
                              uint16_t *ink)
{
    long double coverage = (long double)darkness / CHARACTER_PALETTE_MAX_DARKNESS;
    long double error = 0;
    for (size_t channel = 0; channel < 3; ++channel) {
        long double component = coverage > 0 ? 1 - (1 - target[channel]) / coverage : 0;
        if (component < 0)
            component = 0;
        if (component > 1)
            component = 1;
        ink[channel] = (uint16_t)(component * 65535 + 0.5L);
        long double predicted = 1 - coverage + coverage * ink[channel] / 65535;
        long double difference = predicted - target[channel];
        error += difference * difference;
    }
    return error;
}

static unsigned char selectColorCharacter(const long double *target,
                                           const CharacterPaletteEntry *palette,
                                           size_t paletteCount, uint16_t *ink)
{
    long double errors[PRINTABLE_ASCII_COUNT];
    long double minimum = LDBL_MAX;
    uint16_t candidateInk[3];
    for (size_t index = 0; index < paletteCount; ++index) {
        errors[index] = colorError(target, palette[index].darkness, candidateInk);
        if (errors[index] < minimum)
            minimum = errors[index];
    }
    long double targetDarkness = (1 - (299 * target[0] + 587 * target[1] +
                                        114 * target[2]) / 1000) *
                                 CHARACTER_PALETTE_MAX_DARKNESS;
    long double toleranceSquared = 3.0L / (255 * 255);
    long double bestDistance = LDBL_MAX;
    size_t best = 0;
    for (size_t index = 0; index < paletteCount; ++index) {
        long double excess = errors[index] - minimum - toleranceSquared;
        if (excess > 0 && excess * excess > 4 * minimum * toleranceSquared)
            continue;
        long double distance = palette[index].darkness - targetDarkness;
        if (distance < 0)
            distance = -distance;
        if (distance < bestDistance ||
            (distance == bestDistance &&
             (palette[index].darkness < palette[best].darkness ||
              (palette[index].darkness == palette[best].darkness &&
               palette[index].character < palette[best].character)))) {
            best = index;
            bestDistance = distance;
        }
    }
    colorError(target, palette[best].darkness, ink);
    return palette[best].character;
}

static bool writeScaledPixels(FILE *fp, const char *filename, Image *img,
                              const ToneMapping *tone, size_t block, bool legacyPalette,
                              const CharacterPaletteEntry *palette, size_t paletteCount,
                              long double rowRatio, const unsigned char *inverted,
                              FILE *colors)
{
    size_t columns, rows;
    if (!scaledDimensions(img->width, img->height, block, rowRatio, &columns, &rows)) {
        fprintf(stderr, "Invalid scaled image dimensions\n");
        return false;
    }
    size_t blockRows = 1 + (img->height - 1) / block;
    if (columns > SIZE_MAX / ((colors ? 3 : 1) * sizeof(long double))) {
        fprintf(stderr, "Image row is too large\n");
        return false;
    }
    long double *source = calloc(columns, sizeof(*source));
    long double *result = calloc(columns, sizeof(*result));
    long double *colorSource = colors ? calloc(columns * 3, sizeof(*colorSource)) : NULL;
    long double *colorResult = colors ? calloc(columns * 3, sizeof(*colorResult)) : NULL;
    if (!source || !result || (colors && (!colorSource || !colorResult))) {
        fprintf(stderr, "Unable to allocate image row\n");
        free(source);
        free(result);
        free(colorSource);
        free(colorResult);
        return false;
    }

    size_t nextRow = 0;
    bool success = false;
    if (colors && fprintf(colors, "P6\n%zu %zu\n65535\n", columns, rows) < 0)
        goto done;
    for (size_t y = 0; y < rows; ++y) {
        long double start = (long double)y * blockRows / rows;
        long double end = (long double)(y + 1) * blockRows / rows;
        memset(result, 0, columns * sizeof(*result));
        if (colors)
            memset(colorResult, 0, columns * 3 * sizeof(*colorResult));
        size_t first = (size_t)start;
        size_t last = (size_t)end;
        if (last >= blockRows)
            last = blockRows - 1;
        for (size_t r = first; r <= last; ++r) {
            long double left = start > r ? start : (long double)r;
            long double right = end < (long double)(r + 1) ? end : (long double)(r + 1);
            if (right <= left)
                continue;
            if (r >= nextRow) {
                if (!readBlockRow(img, block, columns, r, source))
                    goto done;
                if (colors && !readColorBlockRow(img, block, columns, r, colorSource))
                    goto done;
                nextRow = r + 1;
            }
            for (size_t x = 0; x < columns; ++x)
                result[x] += source[x] * (right - left);
            if (colors)
                for (size_t component = 0; component < columns * 3; ++component)
                    colorResult[component] += colorSource[component] * (right - left);
        }
        for (size_t x = 0; x < columns; ++x) {
            long double value = result[x] / (end - start);
            if (value < tone->low)
                value = tone->low;
            if (value > tone->high)
                value = tone->high;
            unsigned char character;
            if (colors) {
                long double target[3];
                uint16_t ink[3];
                unsigned char bytes[6];
                for (size_t channel = 0; channel < 3; ++channel)
                    target[channel] = colorResult[3 * x + channel] / (end - start);
                character = selectColorCharacter(target, palette, paletteCount, ink);
                for (size_t channel = 0; channel < 3; ++channel) {
                    bytes[2 * channel] = (unsigned char)(ink[channel] >> 8);
                    bytes[2 * channel + 1] = (unsigned char)ink[channel];
                }
                if (fwrite(bytes, sizeof(bytes), 1, colors) != 1) {
                    fprintf(stderr, "Error writing temporary color grid\n");
                    goto done;
                }
            } else if (legacyPalette) {
                long double scaled = 10 * (value - tone->low) / (tone->high - tone->low);
                scaled += 64 * LDBL_EPSILON * (1 + scaled);
                if (scaled > 10)
                    scaled = 10;
                size_t index = 10u - (size_t)scaled;
                character = (unsigned char)legacyCharacters[index];
            } else {
                uint32_t darkness = tone->minDarkness +
                    (uint32_t)((tone->high - value) * (tone->maxDarkness - tone->minDarkness) /
                               (tone->high - tone->low) + 0.5L);
                character = selectMeasuredCharacter(darkness, palette, paletteCount);
            }
            if (inverted)
                character = inverted[character];
            if (fputc(character, fp) == EOF) {
                fprintf(stderr, "Error writing output file '%s'\n", filename);
                goto done;
            }
        }
        if (fputc('\n', fp) == EOF) {
            fprintf(stderr, "Error writing output file '%s'\n", filename);
            goto done;
        }
    }
    success = true;
done:
    free(source);
    free(result);
    free(colorSource);
    free(colorResult);
    return success;
}

static bool writeImage(const char *filename, Image *img, bool contrast, bool paletteRange,
                       bool legacy, size_t block, bool legacyPalette,
                       const CharacterPaletteEntry *palette, size_t paletteCount,
                       long double rowRatio, const unsigned char *inverted, FILE *colors)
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

    ToneMapping tone = toneMapping(img, contrast, paletteRange, palette, paletteCount);
    success = legacy ? writeLegacyPixels(fp, filename, img, &tone, legacyPalette,
                                         palette, paletteCount, inverted) :
                       writeScaledPixels(fp, filename, img, &tone, block, legacyPalette,
                                         palette, paletteCount, rowRatio, inverted, colors);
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

static bool readProfileInteger(FILE *fp, const char *expected, unsigned int *value)
{
    char field[32];
    if (fscanf(fp, "%31s %u", field, value) != 2 || strcmp(field, expected) != 0)
        return false;
    return true;
}

static bool readProfileMetric(FILE *fp, const char *expected, long double *value)
{
    char field[32], text[64], *end;
    if (fscanf(fp, "%31s %63s", field, text) != 2 || strcmp(field, expected) != 0)
        return false;
    errno = 0;
    long double parsed = strtold(text, &end);
    if (errno == ERANGE || *end || !(parsed > 0) || parsed > 10)
        return false;
    *value = parsed;
    return true;
}

static bool readProfileNumber(FILE *fp, const char *expected, long double maximum)
{
    char field[32], text[64], *end;
    if (fscanf(fp, "%31s %63s", field, text) != 2 || strcmp(field, expected) != 0)
        return false;
    errno = 0;
    long double parsed = strtold(text, &end);
    if (errno == ERANGE || *end || !(parsed > 0) || parsed > maximum)
        return false;
    return true;
}

static bool readProfileText(FILE *fp, const char *expected)
{
    char field[32], value[128];
    return fscanf(fp, "%31s %127s", field, value) == 2 &&
           strcmp(field, expected) == 0;
}

static bool readProfileHash(FILE *fp)
{
    char field[32], digest[65];
    if (fscanf(fp, "%31s %64s", field, digest) != 2 ||
        strcmp(field, "font_sha256") != 0 || strlen(digest) != 64)
        return false;
    for (size_t i = 0; i < 64; ++i) {
        if (!isxdigit((unsigned char)digest[i]))
            return false;
    }
    return true;
}

static bool loadPaletteProfile(const char *filename, PaletteProfile *profile)
{
    FILE *fp = fopen(filename, "r");
    if (!fp) {
        fprintf(stderr, "Unable to open palette profile '%s': %s\n", filename, strerror(errno));
        return false;
    }

    char magic[32];
    unsigned int version, dpi;
    bool valid = fscanf(fp, "%31s %u", magic, &version) == 2 &&
                 strcmp(magic, "ASCIIART-PALETTE") == 0 &&
                 (version == 1 || version == 2);
    if (valid && version == 1) {
        unsigned int fontSize;
        valid = readProfileInteger(fp, "font_size", &fontSize) && fontSize > 0 &&
                fontSize <= 1000 &&
                readProfileInteger(fp, "dpi", &dpi) && dpi > 0 && dpi <= 1200 &&
                readProfileHash(fp);
    } else if (valid) {
        valid = readProfileNumber(fp, "font_size", 1000) &&
                readProfileInteger(fp, "dpi", &dpi) && dpi > 0 && dpi <= 1200 &&
                readProfileHash(fp) && readProfileText(fp, "renderer") &&
                readProfileText(fp, "metrics_source");
    }
    valid = valid &&
            readProfileMetric(fp, "advance", &profile->advance) &&
            readProfileMetric(fp, "leading", &profile->leading) &&
            profile->advance / profile->leading <= 2;
    if (!valid) {
        fprintf(stderr, "Invalid palette profile '%s'\n", filename);
        fclose(fp);
        return false;
    }

    bool seen[PRINTABLE_ASCII_COUNT] = {false};
    for (size_t i = 0; i < PRINTABLE_ASCII_COUNT; ++i) {
        unsigned int code, darkness, balanced;
        if (fscanf(fp, "%u %u %u", &code, &darkness, &balanced) != 3 ||
            code < 32 || code > 126 || darkness > CHARACTER_PALETTE_MAX_DARKNESS ||
            balanced > 1 || seen[code - 32]) {
            fprintf(stderr, "Invalid character data in palette profile '%s'\n", filename);
            fclose(fp);
            return false;
        }
        seen[code - 32] = true;
        profile->measured[i].character = (unsigned char)code;
        profile->measured[i].darkness = darkness;
        ++profile->measuredCount;
        if (balanced) {
            profile->balanced[profile->balancedCount++] = profile->measured[i];
        }
    }
    int trailing;
    while ((trailing = fgetc(fp)) != EOF) {
        if (!isspace((unsigned char)trailing)) {
            fprintf(stderr, "Unexpected data in palette profile '%s'\n", filename);
            fclose(fp);
            return false;
        }
    }
    bool readError = ferror(fp);
    int closeResult = fclose(fp);
    if (readError || closeResult != 0 || profile->balancedCount != 11) {
        fprintf(stderr, "Invalid or unreadable palette profile '%s'\n", filename);
        return false;
    }
    return true;
}

static bool buildPalette(const char *preset, const char *customCharacters,
                         const CharacterPaletteEntry *measured, size_t measuredCount,
                         const CharacterPaletteEntry *balanced, size_t balancedCount,
                         bool *legacyPalette, const CharacterPaletteEntry **palette,
                         size_t *paletteCount, CharacterPaletteEntry *customPalette)
{
    *legacyPalette = false;
    if (customCharacters) {
        size_t length = strlen(customCharacters);
        bool seen[PRINTABLE_ASCII_COUNT] = {false};
        if (!length || length > PRINTABLE_ASCII_COUNT) {
            fprintf(stderr, "--characters must contain 1 to 95 printable ASCII characters\n");
            return false;
        }
        for (size_t i = 0; i < length; ++i) {
            unsigned char character = (unsigned char)customCharacters[i];
            if (character < 32 || character > 126) {
                fprintf(stderr, "--characters accepts printable ASCII only\n");
                return false;
            }
            size_t code = character - 32;
            if (seen[code]) {
                fprintf(stderr, "--characters must not contain duplicates\n");
                return false;
            }
            seen[code] = true;

            const CharacterPaletteEntry *entry = NULL;
            for (size_t j = 0; j < measuredCount; ++j) {
                if (measured[j].character == character) {
                    entry = &measured[j];
                    break;
                }
            }
            if (!entry) {
                fprintf(stderr, "No measured darkness is available for character code %u\n",
                        (unsigned int)character);
                return false;
            }
            size_t position = i;
            while (position > 0 &&
                   (customPalette[position - 1].darkness > entry->darkness ||
                    (customPalette[position - 1].darkness == entry->darkness &&
                     customPalette[position - 1].character > entry->character))) {
                customPalette[position] = customPalette[position - 1];
                --position;
            }
            customPalette[position] = *entry;
        }
        *palette = customPalette;
        *paletteCount = length;
        return true;
    }

    if (strcmp(preset, "legacy") == 0) {
        *legacyPalette = true;
        *palette = NULL;
        *paletteCount = 0;
        return true;
    }
    if (strcmp(preset, "measured") == 0) {
        *palette = measured;
        *paletteCount = measuredCount;
        return true;
    }
    if (strcmp(preset, "balanced") == 0) {
        *palette = balanced;
        *paletteCount = balancedCount;
        return true;
    }
    fprintf(stderr, "Invalid charset '%s' (use legacy, measured, or balanced)\n", preset);
    return false;
}

static void buildInvertedPalette(bool legacyPalette, const CharacterPaletteEntry *palette,
                                 size_t paletteCount, unsigned char *inverted)
{
    unsigned char characters[PRINTABLE_ASCII_COUNT];
    if (legacyPalette) {
        paletteCount = sizeof(legacyCharacters) - 1;
        memcpy(characters, legacyCharacters, paletteCount);
    } else {
        CharacterPaletteEntry sorted[PRINTABLE_ASCII_COUNT];
        for (size_t i = 0; i < paletteCount; ++i) {
            CharacterPaletteEntry entry = palette[i];
            size_t position = i;
            while (position > 0 &&
                   (sorted[position - 1].darkness > entry.darkness ||
                    (sorted[position - 1].darkness == entry.darkness &&
                     sorted[position - 1].character > entry.character))) {
                sorted[position] = sorted[position - 1];
                --position;
            }
            sorted[position] = entry;
        }
        for (size_t i = 0; i < paletteCount; ++i)
            characters[i] = sorted[i].character;
    }
    for (size_t i = 0; i < paletteCount; ++i)
        inverted[characters[i]] = characters[paletteCount - 1 - i];
}

static bool parsePositiveSize(const char *text, size_t *value)
{
    char *end;
    errno = 0;
    uintmax_t parsed = strtoumax(text, &end, 10);
    if (!isdigit((unsigned char)text[0]) || *end || errno == ERANGE ||
        parsed == 0 || parsed > SIZE_MAX)
        return false;
    *value = (size_t)parsed;
    return true;
}

static bool parsePositiveMetric(const char *text, long double *value)
{
    char *end;
    errno = 0;
    long double parsed = strtold(text, &end);
    if (*end || errno == ERANGE || !(parsed > 0) || parsed > 10)
        return false;
    *value = parsed;
    return true;
}

int main(int argc, char *argv[])
{
    if (argc >= 2 && strcmp(argv[1], "--grid-dimensions") == 0) {
        size_t width, height, block, columns, rows;
        long double advance, leading;
        if (argc != 7 ||
            !parsePositiveSize(argv[2], &width) ||
            !parsePositiveSize(argv[3], &height) ||
            !parsePositiveSize(argv[4], &block) ||
            !parsePositiveMetric(argv[5], &advance) ||
            !parsePositiveMetric(argv[6], &leading) ||
            advance / leading > 2 ||
            !scaledDimensions(width, height, block, advance / leading, &columns, &rows)) {
            fprintf(stderr, "Usage: %s --grid-dimensions WIDTH HEIGHT BLOCK ADVANCE LEADING\n",
                    argv[0]);
            return 1;
        }
        if (printf("%zu %zu\n", columns, rows) < 0) {
            fprintf(stderr, "Error writing scaled image dimensions\n");
            return 1;
        }
        return 0;
    }
    if (argc >= 2 && strcmp(argv[1], "--dimensions") == 0) {
        if (argc != 3) {
            fprintf(stderr, "Usage: %s --dimensions <input_image_file>\n", argv[0]);
            return 1;
        }
        Image img = {0};
        bool success = readImage(argv[2], &img);
        if (success && printf("%zu %zu\n", img.width, img.height) < 0) {
            fprintf(stderr, "Error writing image dimensions\n");
            success = false;
        }
        if (img.luminance && fclose(img.luminance) != 0) {
            fprintf(stderr, "Error closing temporary image data\n");
            success = false;
        }
        return success ? 0 : 1;
    }
    if (argc < 4) {
        fprintf(stderr, "Usage: %s <input_image_file> <output_txt_file> <0/1> "
                        "[--block-size N | --legacy] [--charset legacy|measured|balanced | "
                        "--characters CHARS] [--palette FILE] "
                        "[--tone-map absolute|palette-range] [--invert]\n", argv[0]);
        return 1;
    }
    if (strcmp(argv[3], "0") != 0 && strcmp(argv[3], "1") != 0) {
        fprintf(stderr, "Error: contrast_flag must be 0 or 1\n");
        return 1;
    }
    size_t block = 1;
    bool legacy = false, blockSpecified = false;
    bool charsetSpecified = false, charactersSpecified = false, paletteSpecified = false;
    bool toneSpecified = false, paletteRange = false, invert = false;
    const char *charset = "legacy";
    const char *customCharacters = NULL;
    const char *paletteFilename = NULL;
    const char *colorFilename = NULL;
    for (int i = 4; i < argc; ++i) {
        if (strcmp(argv[i], "--legacy") == 0 && !legacy) {
            legacy = true;
        } else if (strcmp(argv[i], "--invert") == 0 && !invert) {
            invert = true;
        } else if (strcmp(argv[i], "--block-size") == 0 && !blockSpecified && i + 1 < argc) {
            const char *text = argv[++i];
            char *end;
            errno = 0;
            uintmax_t value = strtoumax(text, &end, 10);
            if (!isdigit((unsigned char)text[0]) || *end || errno == ERANGE ||
                value == 0 || value > SIZE_MAX) {
                fprintf(stderr, "Invalid block size '%s'\n", text);
                return 1;
            }
            block = (size_t)value;
            blockSpecified = true;
        } else if (strcmp(argv[i], "--charset") == 0 && !charsetSpecified &&
                   i + 1 < argc) {
            charset = argv[++i];
            charsetSpecified = true;
        } else if (strcmp(argv[i], "--characters") == 0 && !charactersSpecified &&
                   i + 1 < argc) {
            customCharacters = argv[++i];
            charactersSpecified = true;
        } else if (strcmp(argv[i], "--palette") == 0 && !paletteSpecified && i + 1 < argc) {
            paletteFilename = argv[++i];
            paletteSpecified = true;
        } else if (strcmp(argv[i], "--color-grid") == 0 && !colorFilename && i + 1 < argc) {
            colorFilename = argv[++i];
        } else if (strcmp(argv[i], "--tone-map") == 0 && !toneSpecified && i + 1 < argc) {
            const char *mode = argv[++i];
            if (strcmp(mode, "palette-range") == 0)
                paletteRange = true;
            else if (strcmp(mode, "absolute") != 0) {
                fprintf(stderr, "Invalid tone map '%s' (use absolute or palette-range)\n", mode);
                return 1;
            }
            toneSpecified = true;
        } else {
            fprintf(stderr, "Invalid option '%s'\n", argv[i]);
            return 1;
        }
    }
    if (legacy && blockSpecified) {
        fprintf(stderr, "--legacy and --block-size cannot be combined\n");
        return 1;
    }
    if (charsetSpecified && charactersSpecified) {
        fprintf(stderr, "--charset and --characters cannot be combined\n");
        return 1;
    }
    if (colorFilename && (!paletteSpecified || legacy || invert || toneSpecified ||
                          argv[3][0] != '0' || strcmp(colorFilename, argv[2]) == 0)) {
        fprintf(stderr, "--color-grid requires a palette and unmodified image tones\n");
        return 1;
    }

    PaletteProfile profile = {0};
    const CharacterPaletteEntry *measured = measuredPalette;
    size_t measuredCount = sizeof(measuredPalette) / sizeof(measuredPalette[0]);
    const CharacterPaletteEntry *balanced = balancedPalette;
    size_t balancedCount = sizeof(balancedPalette) / sizeof(balancedPalette[0]);
    long double rowRatio = 2055.0L / 4096;
    if (paletteSpecified) {
        if (!loadPaletteProfile(paletteFilename, &profile))
            return 1;
        measured = profile.measured;
        measuredCount = profile.measuredCount;
        balanced = profile.balanced;
        balancedCount = profile.balancedCount;
        rowRatio = profile.advance / profile.leading;
        if (!charsetSpecified)
            charset = "measured";
    }

    bool legacyPalette;
    const CharacterPaletteEntry *palette;
    size_t paletteCount;
    CharacterPaletteEntry customPalette[PRINTABLE_ASCII_COUNT];
    if (!buildPalette(charset, customCharacters, measured, measuredCount,
                      balanced, balancedCount, &legacyPalette, &palette,
                      &paletteCount, customPalette))
        return 1;
    if ((paletteRange || colorFilename) && legacyPalette &&
        !buildPalette(charset, legacyCharacters, measured, measuredCount,
                      balanced, balancedCount, &legacyPalette, &palette,
                      &paletteCount, customPalette))
        return 1;

    unsigned char inverted[128];
    if (invert)
        buildInvertedPalette(legacyPalette, palette, paletteCount, inverted);

    Image img = {.colorAware = colorFilename != NULL};
    bool success = readImage(argv[1], &img);
    FILE *colors = NULL;
    bool colorCreated = false;
    if (success && colorFilename) {
        int fd = open(colorFilename, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
        if (fd < 0) {
            fprintf(stderr, "Unable to create color grid '%s': %s\n", colorFilename, strerror(errno));
            success = false;
        } else {
            colorCreated = true;
            colors = fdopen(fd, "wb");
            if (!colors) {
                fprintf(stderr, "Unable to open color grid '%s': %s\n", colorFilename, strerror(errno));
                close(fd);
                success = false;
            }
        }
    }
    if (success)
        success = writeImage(argv[2], &img, argv[3][0] == '1', paletteRange, legacy, block,
                             legacyPalette, palette, paletteCount, rowRatio,
                             invert ? inverted : NULL, colors);
    if (colors && fclose(colors) != 0) {
        fprintf(stderr, "Error closing color grid '%s'\n", colorFilename);
        success = false;
    }
    if (!success && colorCreated && unlink(colorFilename) != 0)
        fprintf(stderr, "Unable to remove color grid '%s': %s\n", colorFilename, strerror(errno));
    if (img.luminance && fclose(img.luminance) != 0) {
        fprintf(stderr, "Error closing temporary image data\n");
        success = false;
    }
    if (img.rgb && fclose(img.rgb) != 0) {
        fprintf(stderr, "Error closing temporary color data\n");
        success = false;
    }
    return success ? 0 : 1;
}
