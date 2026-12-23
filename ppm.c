#ifdef __APPLE__
#define _DARWIN_C_SOURCE
#endif
#define _POSIX_C_SOURCE 200809L
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <float.h>
#include <inttypes.h>
#include <limits.h>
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
#include <webp/demux.h>
#include <libheif/heif.h>
#include <libheif/heif_items.h>
#include <libheif/heif_properties.h>
#include <libheif/heif_sequences.h>
#include <tiffio.h>
#include <lcms2.h>
#include <libexif/exif-data.h>
#include <libexif/exif-entry.h>
#include <libexif/exif-utils.h>

#include "character_palette.h"

#if LIBHEIF_NUMERIC_VERSION < ((1 << 24) | (23 << 16) | (7 << 8))
#error "libheif 1.23.7 or newer is required"
#endif

#define PRINTABLE_ASCII_COUNT 95u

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
    FILE *normalized;
    off_t normalizedDataOffset;
    const char *normalizedPath;
    bool colorAware;
    bool invert;
    bool autoOrient;
    bool colorManaged;
    unsigned int orientation;
    size_t sourceWidth, sourceHeight;
    const char *thumbnailPath;
    size_t thumbnailMaxEdge;
    bool thumbnailWritten;
    unsigned char *thumbnailPixels;
} Image;

typedef struct {
    cmsHPROFILE input;
    cmsHPROFILE output;
    cmsHTRANSFORM transform8;
    cmsHTRANSFORM transform16;
} ColorTransform;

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

static bool validImageDimensions(const Image *img)
{
    if (!img->width || !img->height || img->width > SIZE_MAX / img->height ||
        img->width * img->height > SIZE_MAX / sizeof(uint32_t)) {
        fprintf(stderr, "Invalid image size\n");
        return false;
    }
    return true;
}

static bool startImage(Image *img)
{
    if (!validImageDimensions(img))
        return false;
    img->luminance = tmpfile();
    if (!img->luminance) {
        fprintf(stderr, "Unable to create temporary image data: %s\n", strerror(errno));
        return false;
    }
    if (img->thumbnailPath) {
        if (img->width > SIZE_MAX / img->height ||
            img->width * img->height > SIZE_MAX / 4) {
            fprintf(stderr, "Unable to allocate thumbnail raster: image is too large\n");
            return false;
        }
        img->thumbnailPixels = calloc(img->width * img->height, 4);
        if (!img->thumbnailPixels) {
            fprintf(stderr, "Unable to allocate thumbnail raster\n");
            return false;
        }
    }
    if (img->colorAware) {
        img->rgb = tmpfile();
        if (!img->rgb) {
            fprintf(stderr, "Unable to create temporary color data: %s\n", strerror(errno));
            return false;
        }
    }
    if (img->normalizedPath) {
        int fd = open(img->normalizedPath, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
        if (fd < 0) {
            fprintf(stderr, "Unable to create normalized image: %s\n", strerror(errno));
            return false;
        }
        img->normalized = fdopen(fd, "wb");
        if (!img->normalized) {
            fprintf(stderr, "Unable to open normalized image: %s\n", strerror(errno));
            close(fd);
            return false;
        }
        if (fprintf(img->normalized, "P6\n%zu %zu\n65535\n", img->width, img->height) < 0) {
            fprintf(stderr, "Unable to write normalized image header\n");
            return false;
        }
        img->normalizedDataOffset = ftello(img->normalized);
    }
    img->minLuminance = UINT32_MAX;
    img->maxLuminance = 0;
    return true;
}

static bool writeNormalizedPixel(Image *img, uint32_t r, uint32_t g, uint32_t b)
{
    if (!img->normalized)
        return true;
    uint32_t scale = img->maxValue ? (uint32_t)img->maxValue : 65535u;
    uint16_t bytes[3] = {
        (uint16_t)((r * 65535u + scale / 2) / scale),
        (uint16_t)((g * 65535u + scale / 2) / scale),
        (uint16_t)((b * 65535u + scale / 2) / scale)
    };
    unsigned char output[6] = {
        (unsigned char)(bytes[0] >> 8), (unsigned char)(bytes[0] & 0xff),
        (unsigned char)(bytes[1] >> 8), (unsigned char)(bytes[1] & 0xff),
        (unsigned char)(bytes[2] >> 8), (unsigned char)(bytes[2] & 0xff)
    };
    if (fwrite(output, sizeof(output), 1, img->normalized) != 1) {
        fprintf(stderr, "Unable to write normalized image raster\n");
        return false;
    }
    return true;
}

static bool stagePixel(Image *img, uint32_t r, uint32_t g, uint32_t b)
{
    if (img->normalized && !writeNormalizedPixel(img, r, g, b))
        return false;
    if (img->invert) {
        r = (uint32_t)img->maxValue - r;
        g = (uint32_t)img->maxValue - g;
        b = (uint32_t)img->maxValue - b;
    }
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

    static bool stagePixelAt(Image *img, size_t x, size_t y,
                             uint32_t r, uint32_t g, uint32_t b)
    {
        size_t outputX = x, outputY = y;
        if (img->autoOrient && img->orientation != 1) {
            switch (img->orientation) {
            case 2: outputX = img->sourceWidth - 1 - x; break;
            case 3:
                outputX = img->sourceWidth - 1 - x;
                outputY = img->sourceHeight - 1 - y;
                break;
            case 4: outputY = img->sourceHeight - 1 - y; break;
            case 5: outputX = y; outputY = x; break;
            case 6: outputX = img->sourceHeight - 1 - y; outputY = x; break;
            case 7:
                outputX = img->sourceHeight - 1 - y;
                outputY = img->sourceWidth - 1 - x;
                break;
            case 8: outputX = y; outputY = img->sourceWidth - 1 - x; break;
            default: break;
            }
        }
        size_t index = outputY * img->width + outputX;
        if (img->normalized) {
            uint32_t scale = img->maxValue ? (uint32_t)img->maxValue : 65535u;
            if (index > (size_t)INT64_MAX / 6 ||
                fseeko(img->normalized,
                       img->normalizedDataOffset + (off_t)(index * 6), SEEK_SET) != 0) {
                fprintf(stderr, "Unable to seek normalized image raster\n");
                return false;
            }
            uint16_t bytes[3] = {
                (uint16_t)((r * 65535u + scale / 2) / scale),
                (uint16_t)((g * 65535u + scale / 2) / scale),
                (uint16_t)((b * 65535u + scale / 2) / scale)
            };
            unsigned char output[6] = {
                (unsigned char)(bytes[0] >> 8), (unsigned char)(bytes[0] & 0xff),
                (unsigned char)(bytes[1] >> 8), (unsigned char)(bytes[1] & 0xff),
                (unsigned char)(bytes[2] >> 8), (unsigned char)(bytes[2] & 0xff)
            };
            if (fwrite(output, sizeof(output), 1, img->normalized) != 1) {
                fprintf(stderr, "Unable to write normalized image raster\n");
                return false;
            }
        }
        if (img->thumbnailPixels) {
            unsigned char *pixel = img->thumbnailPixels + index * 4;
            pixel[0] = r > 255u ? 255u : (unsigned char)r;
            pixel[1] = g > 255u ? 255u : (unsigned char)g;
            pixel[2] = b > 255u ? 255u : (unsigned char)b;
            pixel[3] = 255u;
        }
        if (img->autoOrient && img->orientation != 1) {
            if (index > (size_t)INT64_MAX / sizeof(uint32_t) ||
                fseeko(img->luminance, (off_t)(index * sizeof(uint32_t)), SEEK_SET) != 0) {
                fprintf(stderr, "Error seeking temporary image data\n");
                return false;
            }
        }
        if (img->invert) {
            r = (uint32_t)img->maxValue - r;
            g = (uint32_t)img->maxValue - g;
            b = (uint32_t)img->maxValue - b;
        }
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
            if (img->autoOrient && img->orientation != 1 &&
                (index > (size_t)INT64_MAX / (3 * sizeof(uint16_t)) ||
                 fseeko(img->rgb, (off_t)(index * 3 * sizeof(uint16_t)), SEEK_SET) != 0)) {
                fprintf(stderr, "Error seeking temporary color data\n");
                return false;
            }
            uint16_t rgb[3] = {(uint16_t)r, (uint16_t)g, (uint16_t)b};
            if (fwrite(rgb, sizeof(rgb), 1, img->rgb) != 1) {
                fprintf(stderr, "Error writing temporary color data\n");
                return false;
            }
        }
        return true;
    }

    static bool prepareOrientation(Image *img)
    {
        img->sourceWidth = img->width;
        img->sourceHeight = img->height;
        if (!img->autoOrient || img->orientation < 5)
            return true;
        img->width = img->sourceHeight;
        img->height = img->sourceWidth;
        return true;
    }

    static void closeColorTransform(ColorTransform *color)
    {
        if (color->transform8)
            cmsDeleteTransform(color->transform8);
        if (color->transform16)
            cmsDeleteTransform(color->transform16);
        if (color->input)
            cmsCloseProfile(color->input);
        if (color->output)
            cmsCloseProfile(color->output);
        memset(color, 0, sizeof(*color));
    }

    static bool initializeColorTransform(ColorTransform *color)
    {
        color->output = cmsCreate_sRGBProfile();
        if (!color->input || !color->output) {
            fprintf(stderr, "Invalid embedded ICC profile\n");
            closeColorTransform(color);
            return false;
        }
        if (cmsGetColorSpace(color->input) != cmsSigRgbData) {
            fprintf(stderr, "Unsupported ICC profile color space; RGB profiles are required\n");
            closeColorTransform(color);
            return false;
        }
        color->transform8 = cmsCreateTransform(color->input, TYPE_RGB_8, color->output,
                                               TYPE_RGB_8, INTENT_RELATIVE_COLORIMETRIC, 0);
        color->transform16 = cmsCreateTransform(color->input, TYPE_RGB_16, color->output,
                                                TYPE_RGB_16, INTENT_RELATIVE_COLORIMETRIC, 0);
        if (!color->transform8 || !color->transform16) {
            fprintf(stderr, "Unable to initialize ICC color conversion\n");
            closeColorTransform(color);
            return false;
        }
        return true;
    }

    static bool startColorTransform(ColorTransform *color, const void *profile, size_t size)
    {
        color->input = profile ? cmsOpenProfileFromMem(profile, (cmsUInt32Number)size) :
                                 cmsCreate_sRGBProfile();
        return initializeColorTransform(color);
    }

static bool startHEIFColorTransform(ColorTransform *color, const heif_color_profile_nclx *nclx)
{
    cmsCIExyY white = {0.3127, 0.3290, 1.0};
    cmsCIExyYTRIPLE primaries;
    if (nclx->color_primaries == 1) {
        primaries = (cmsCIExyYTRIPLE){{0.640, 0.330, 1.0}, {0.300, 0.600, 1.0},
                                     {0.150, 0.060, 1.0}};
    } else if (nclx->color_primaries == 9) {
        primaries = (cmsCIExyYTRIPLE){{0.708, 0.292, 1.0}, {0.170, 0.797, 1.0},
                                     {0.131, 0.046, 1.0}};
    } else if (nclx->color_primaries == 12) {
        primaries = (cmsCIExyYTRIPLE){{0.680, 0.320, 1.0}, {0.265, 0.690, 1.0},
                                     {0.150, 0.060, 1.0}};
    } else {
        fprintf(stderr, "Unsupported HEIF color metadata: color primaries\n");
        return false;
    }
    cmsFloat64Number parameters[5];
    if (nclx->transfer_characteristics == 13) {
        cmsFloat64Number srgb[] = {2.4, 1.0 / 1.055, 0.055 / 1.055, 1.0 / 12.92, 0.04045};
        memcpy(parameters, srgb, sizeof(parameters));
    } else if (nclx->transfer_characteristics == 1 || nclx->transfer_characteristics == 6) {
        cmsFloat64Number bt709[] = {1.0 / 0.45, 1.0 / 1.099, 0.099 / 1.099,
                                    1.0 / 4.5, 0.081};
        memcpy(parameters, bt709, sizeof(parameters));
    } else {
        fprintf(stderr, "Unsupported HEIF color metadata: transfer characteristics\n");
        return false;
    }
    if (nclx->matrix_coefficients != 0 && nclx->matrix_coefficients != 1 &&
        nclx->matrix_coefficients != 6 && nclx->matrix_coefficients != 9) {
        fprintf(stderr, "Unsupported HEIF color metadata: matrix coefficients\n");
        return false;
    }
    cmsToneCurve *curve = cmsBuildParametricToneCurve(NULL, 4, parameters);
    if (!curve) {
        fprintf(stderr, "Unable to initialize HEIF color metadata\n");
        return false;
    }
    cmsToneCurve *curves[] = {curve, curve, curve};
    color->input = cmsCreateRGBProfile(&white, &primaries, curves);
    cmsFreeToneCurve(curve);
    return initializeColorTransform(color);
}

    static void transformPixel8(const ColorTransform *color, uint32_t rgb[3])
    {
        if (color->transform8) {
            unsigned char input[3] = {(unsigned char)rgb[0], (unsigned char)rgb[1],
                                      (unsigned char)rgb[2]};
            unsigned char output[3];
            cmsDoTransform(color->transform8, input, output, 1);
            for (size_t c = 0; c < 3; ++c)
                rgb[c] = output[c];
        }
    }

    static void transformPixel16(const ColorTransform *color, uint32_t rgb[3])
    {
        if (color->transform16) {
            uint16_t input[3] = {(uint16_t)rgb[0], (uint16_t)rgb[1], (uint16_t)rgb[2]};
            uint16_t output[3];
            cmsDoTransform(color->transform16, input, output, 1);
            for (size_t c = 0; c < 3; ++c)
                rgb[c] = output[c];
        }
    }

    static bool exifOrientation(const unsigned char *data, size_t size, unsigned int *orientation)
    {
        if (size < 8 || size > 16u * 1024u * 1024u)
            return false;
        bool little;
        if (data[0] == 'I' && data[1] == 'I')
            little = true;
        else if (data[0] == 'M' && data[1] == 'M')
            little = false;
        else
            return false;
    #define TIFF16(offset) (little ? ((uint16_t)data[(offset)] | ((uint16_t)data[(offset) + 1] << 8)) : \
                                  (((uint16_t)data[(offset)] << 8) | data[(offset) + 1]))
    #define TIFF32(offset) (little ? ((uint32_t)TIFF16(offset) | ((uint32_t)TIFF16((offset) + 2) << 16)) : \
                                  (((uint32_t)TIFF16(offset) << 16) | TIFF16((offset) + 2)))
        if (TIFF16(2) != 42)
            return false;
        uint32_t ifd = TIFF32(4);
        if (ifd > size - 2)
            return false;
        uint16_t entries = TIFF16(ifd);
        if ((size_t)entries > (size - (size_t)ifd - 2) / 12)
            return false;
        *orientation = 1;
        bool hasOrientation = false;
        for (size_t i = 0; i < entries; ++i) {
            size_t entry = (size_t)ifd + 2 + i * 12;
            if (TIFF16(entry) == 0x0112) {
                if (TIFF16(entry + 2) != 3 || TIFF32(entry + 4) != 1)
                    return false;
                hasOrientation = true;
            }
        }
    #undef TIFF16
    #undef TIFF32
        if (hasOrientation) {
            if (size > UINT_MAX - 6)
                return false;
            unsigned char *payload = malloc(size + 6);
            if (!payload)
                return false;
            memcpy(payload, "Exif\0\0", 6);
            memcpy(payload + 6, data, size);
            ExifData *exif = exif_data_new_from_data(payload, (unsigned int)(size + 6));
            free(payload);
            if (!exif)
                return false;
            ExifEntry *entry = exif_content_get_entry(exif->ifd[EXIF_IFD_0],
                                                       EXIF_TAG_ORIENTATION);
            if (!entry || entry->format != EXIF_FORMAT_SHORT || entry->components != 1 ||
                entry->size < 2) {
                exif_data_unref(exif);
                return false;
            }
            unsigned int value = exif_get_short(entry->data,
                                                 exif_data_get_byte_order(exif));
            exif_data_unref(exif);
            if (value < 1 || value > 8)
                return false;
            *orientation = value;
        }
        return true;
    }
static cmsHPROFILE gammaProfile(double gamma, const cmsCIExyY *whitePoint,
                                const cmsCIExyYTRIPLE *chromaticities)
{
    if (!(gamma > 0.0) || gamma > 10.0)
        return NULL;
    cmsCIExyY defaultWhite = {0.3127, 0.3290, 1.0};
    cmsCIExyYTRIPLE defaultPrimaries = {
        {0.6400, 0.3300, 1.0}, {0.3000, 0.6000, 1.0}, {0.1500, 0.0600, 1.0}
    };
    if (!whitePoint)
        whitePoint = &defaultWhite;
    if (!chromaticities)
        chromaticities = &defaultPrimaries;
    const cmsCIExyY *points[] = {
        whitePoint, &chromaticities->Red, &chromaticities->Green, &chromaticities->Blue
    };
    for (size_t i = 0; i < sizeof(points) / sizeof(points[0]); ++i) {
        if (!(points[i]->x > 0.0) || !(points[i]->y > 0.0) ||
            points[i]->x + points[i]->y > 1.0)
            return NULL;
    }
    cmsToneCurve *curve = cmsBuildGamma(NULL, 1.0 / gamma);
    if (!curve)
        return NULL;
    cmsToneCurve *curves[] = {curve, curve, curve};
    cmsHPROFILE profile = cmsCreateRGBProfile(whitePoint, chromaticities, curves);
    cmsFreeToneCurve(curve);
    return profile;
}

static bool isSRGBChromaticity(double x, double y, double expectedX, double expectedY)
{
    double deltaX = x - expectedX, deltaY = y - expectedY;
    return deltaX >= -0.00005 && deltaX <= 0.00005 &&
           deltaY >= -0.00005 && deltaY <= 0.00005;
}

static bool writePPMThumbnail(const char *filename, const Image *img)
{
    size_t width = img->width, height = img->height;
    if (width > img->thumbnailMaxEdge || height > img->thumbnailMaxEdge) {
        if (width >= height) {
            height = (size_t)((long double)height * img->thumbnailMaxEdge / width + 0.5L);
            width = img->thumbnailMaxEdge;
        } else {
            width = (size_t)((long double)width * img->thumbnailMaxEdge / height + 0.5L);
            height = img->thumbnailMaxEdge;
        }
        if (!width)
            width = 1;
        if (!height)
            height = 1;
    }

    png_structp png = png_create_write_struct(PNG_LIBPNG_VER_STRING, NULL, NULL, NULL);
    if (!png) {
        fprintf(stderr, "Unable to allocate thumbnail encoder\n");
        return false;
    }
    png_infop info = png_create_info_struct(png);
    if (!info) {
        png_destroy_write_struct(&png, NULL);
        fprintf(stderr, "Unable to allocate thumbnail metadata\n");
        return false;
    }
    FILE *output = fopen(filename, "wb");
    if (!output) {
        png_destroy_write_struct(&png, &info);
        fprintf(stderr, "Unable to create thumbnail: %s\n", strerror(errno));
        return false;
    }
    unsigned char *row = malloc(width * 3);
    if (!row) {
        fclose(output);
        png_destroy_write_struct(&png, &info);
        fprintf(stderr, "Unable to allocate thumbnail row\n");
        return false;
    }

    if (setjmp(png_jmpbuf(png))) {
        free(row);
        fclose(output);
        png_destroy_write_struct(&png, &info);
        fprintf(stderr, "Unable to write thumbnail PNG\n");
        return false;
    }
    png_init_io(png, output);
    png_set_compression_level(png, 6);
    png_set_IHDR(png, info, (png_uint_32)width, (png_uint_32)height,
                 8, PNG_COLOR_TYPE_RGB, PNG_INTERLACE_NONE,
                 PNG_COMPRESSION_TYPE_DEFAULT, PNG_FILTER_TYPE_DEFAULT);
    png_write_info(png, info);

    if (fflush(img->rgb) != 0) {
        fprintf(stderr, "Unable to finish PPM thumbnail raster\n");
        free(row);
        fclose(output);
        png_destroy_write_struct(&png, &info);
        return false;
    }
    for (size_t y = 0; y < height; ++y) {
        size_t sourceY = (size_t)(((long double)y + 0.5L) * img->height / height);
        for (size_t x = 0; x < width; ++x) {
            size_t sourceX = (size_t)(((long double)x + 0.5L) * img->width / width);
            if (fseek(img->rgb, (long)((sourceY * img->width + sourceX) * sizeof(uint16_t) * 3), SEEK_SET) != 0) {
                fprintf(stderr, "Unable to seek PPM thumbnail raster\n");
                free(row);
                fclose(output);
                png_destroy_write_struct(&png, &info);
                return false;
            }
            uint16_t rgb[3];
            if (fread(rgb, sizeof(rgb), 1, img->rgb) != 1) {
                fprintf(stderr, "Unable to read PPM thumbnail raster\n");
                free(row);
                fclose(output);
                png_destroy_write_struct(&png, &info);
                return false;
            }
            for (size_t channel = 0; channel < 3; ++channel) {
                uint32_t value = ((uint32_t)rgb[channel] * 255u + img->maxValue / 2u) / img->maxValue;
                row[x * 3 + channel] = (unsigned char)(value > 255u ? 255u : value);
            }
        }
        png_write_row(png, row);
    }
    png_write_end(png, info);
    free(row);
    png_destroy_write_struct(&png, &info);
    if (fclose(output) != 0) {
        fprintf(stderr, "Unable to finish thumbnail: %s\n", strerror(errno));
        return false;
    }
    return true;
}

static bool readPPM(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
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

    if (dimensionsOnly)
        return true;

    if (img->thumbnailPath)
        img->colorAware = true;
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
    if (img->thumbnailPath)
        img->thumbnailWritten = writePPMThumbnail(img->thumbnailPath, img);
    return img->thumbnailWritten || !img->thumbnailPath;
}

typedef bool (*Decoder)(FILE *, const char *, Image *, bool);

static bool readPNG(FILE *fp, const char *filename, Image *img, bool dimensionsOnly);
static bool readJPEG(FILE *fp, const char *filename, Image *img, bool dimensionsOnly);
static bool readMPO(FILE *fp, const char *filename, Image *img, bool dimensionsOnly);
static bool readWebP(FILE *fp, const char *filename, Image *img, bool dimensionsOnly);
static bool readHEIF(FILE *fp, const char *filename, Image *img, bool dimensionsOnly);
static bool readTIFF(FILE *fp, const char *filename, Image *img, bool dimensionsOnly);
static bool readGIF(FILE *fp, const char *filename, Image *img, bool dimensionsOnly);
static bool writePPMThumbnail(const char *filename, const Image *img);

typedef struct {
    png_structp png;
    png_infop info;
    unsigned char *row;
} ThumbnailPNGState;

static bool writeHEIFThumbnail(const char *filename, const Image *img,
                               const uint8_t *pixels, size_t stride,
                               bool premultiplied, bool bottomUp,
                               ColorTransform *color)
{
    size_t width = img->width, height = img->height;
    if (width > img->thumbnailMaxEdge || height > img->thumbnailMaxEdge) {
        if (width >= height) {
            height = (size_t)((long double)height * img->thumbnailMaxEdge / width + 0.5L);
            width = img->thumbnailMaxEdge;
        } else {
            width = (size_t)((long double)width * img->thumbnailMaxEdge / height + 0.5L);
            height = img->thumbnailMaxEdge;
        }
        if (!width)
            width = 1;
        if (!height)
            height = 1;
    }
    ThumbnailPNGState *state = calloc(1, sizeof(*state));
    if (!state) {
        fprintf(stderr, "Unable to allocate thumbnail encoder\n");
        return false;
    }
    FILE *output = fopen(filename, "wb");
    if (!output) {
        fprintf(stderr, "Unable to create thumbnail: %s\n", strerror(errno));
        free(state);
        return false;
    }
    state->png = png_create_write_struct(PNG_LIBPNG_VER_STRING, NULL, NULL, NULL);
    if (!state->png)
        goto failed;
    if (setjmp(png_jmpbuf(state->png)))
        goto failed;
    state->info = png_create_info_struct(state->png);
    if (!state->info)
        png_error(state->png, "Unable to allocate thumbnail metadata");
    state->row = malloc(width * 3);
    if (!state->row) {
        fprintf(stderr, "Unable to allocate thumbnail row\n");
        goto failed;
    }
    png_init_io(state->png, output);
    png_set_compression_level(state->png, 6);
    png_set_IHDR(state->png, state->info, (png_uint_32)width, (png_uint_32)height,
                 8, PNG_COLOR_TYPE_RGB, PNG_INTERLACE_NONE,
                 PNG_COMPRESSION_TYPE_DEFAULT, PNG_FILTER_TYPE_DEFAULT);
    png_write_info(state->png, state->info);
    for (size_t y = 0; y < height; ++y) {
        size_t orientedY = (size_t)(((long double)y + 0.5L) * img->height / height);
        for (size_t x = 0; x < width; ++x) {
            size_t orientedX = (size_t)(((long double)x + 0.5L) * img->width / width);
            size_t sourceX = orientedX, sourceY = orientedY;
            if (img->autoOrient) {
                switch (img->orientation) {
                case 2: sourceX = img->sourceWidth - 1 - orientedX; break;
                case 3:
                    sourceX = img->sourceWidth - 1 - orientedX;
                    sourceY = img->sourceHeight - 1 - orientedY;
                    break;
                case 4: sourceY = img->sourceHeight - 1 - orientedY; break;
                case 5: sourceX = orientedY; sourceY = orientedX; break;
                case 6:
                    sourceX = orientedY;
                    sourceY = img->sourceHeight - 1 - orientedX;
                    break;
                case 7:
                    sourceX = img->sourceWidth - 1 - orientedY;
                    sourceY = img->sourceHeight - 1 - orientedX;
                    break;
                case 8:
                    sourceX = img->sourceWidth - 1 - orientedY;
                    sourceY = orientedX;
                    break;
                default: break;
                }
            }
            if (bottomUp)
                sourceY = img->sourceHeight - 1 - sourceY;
            const uint8_t *pixel = pixels + sourceY * stride + sourceX * 4;
            uint32_t alpha = pixel[3], rgb[3] = {pixel[0], pixel[1], pixel[2]};
            if (premultiplied && alpha) {
                for (size_t channel = 0; channel < 3; ++channel) {
                    rgb[channel] = (rgb[channel] * 255u + alpha / 2u) / alpha;
                    if (rgb[channel] > 255)
                        rgb[channel] = 255;
                }
            }
            transformPixel8(color, rgb);
            for (size_t channel = 0; channel < 3; ++channel)
                state->row[x * 3 + channel] = (unsigned char)(
                    (rgb[channel] * alpha + 255u * (255u - alpha) + 127u) / 255u);
        }
        png_write_row(state->png, state->row);
    }
    png_write_end(state->png, state->info);
    free(state->row);
    png_destroy_write_struct(&state->png, &state->info);
    free(state);
    if (fclose(output) != 0) {
        fprintf(stderr, "Unable to finish thumbnail: %s\n", strerror(errno));
        return false;
    }
    return true;

failed:
    free(state->row);
    if (state->png)
        png_destroy_write_struct(&state->png, &state->info);
    free(state);
    fclose(output);
    return false;
}

static bool readImage(const char *filename, Image *img, bool dimensionsOnly)
{
    static const struct { int first; Decoder decode; } decoders[] = {
        { 'P', readPPM }, { 0x89, readPNG }, { 'R', readWebP },
        { 'G', readGIF }, { 'I', readTIFF }, { 'M', readTIFF }
    };
    FILE *fp = fopen(filename, "rb");
    bool success = false;
    if (!fp) {
        fprintf(stderr, "Unable to open file '%s'\n", filename);
        return false;
    }
    unsigned char signature[12] = {0};
    size_t signatureSize = fread(signature, 1, sizeof(signature), fp);
    for (size_t i = signatureSize; i > 0; --i)
        ungetc(signature[i - 1], fp);
    if (signatureSize >= 2 && signature[0] == 0xff && signature[1] == 0xd8) {
        success = readMPO(fp, filename, img, dimensionsOnly);
        goto decoded;
    }
    if (signatureSize >= 12 && memcmp(signature + 4, "ftyp", 4) == 0) {
        success = readHEIF(fp, filename, img, dimensionsOnly);
        goto decoded;
    }
    if (signatureSize >= 4 &&
        ((signature[0] == 'I' && signature[1] == 'I' && signature[2] == 0x2a && signature[3] == 0) ||
         (signature[0] == 'M' && signature[1] == 'M' && signature[2] == 0 && signature[3] == 0x2a))) {
        success = readTIFF(fp, filename, img, dimensionsOnly);
        goto decoded;
    }
    if (signatureSize >= 6 &&
        ((memcmp(signature, "GIF87a", 6) == 0) || (memcmp(signature, "GIF89a", 6) == 0))) {
        success = readGIF(fp, filename, img, dimensionsOnly);
        goto decoded;
    }
    int first = signatureSize ? signature[0] : EOF;
    if (first != EOF) {
        for (size_t i = 0; i < sizeof(decoders) / sizeof(decoders[0]); ++i) {
            if (first == decoders[i].first) {
                success = decoders[i].decode(fp, filename, img, dimensionsOnly);
                goto decoded;
            }
        }
    }
    reportImageReadError(fp, filename, "Invalid image format in");
decoded:
    if (!success)
        goto done;
    if (img->thumbnailPath) {
        if (!img->thumbnailWritten && img->thumbnailPixels) {
            bool savedAutoOrient = img->autoOrient;
            img->autoOrient = false;
            ColorTransform plain = {0};
            img->thumbnailWritten = writeHEIFThumbnail(img->thumbnailPath, img,
                                                        img->thumbnailPixels,
                                                        img->width * 4, false, false, &plain);
            img->autoOrient = savedAutoOrient;
        }
        free(img->thumbnailPixels);
        img->thumbnailPixels = NULL;
        success = img->thumbnailWritten;
        goto done;
    }
    if (dimensionsOnly) {
        success = validImageDimensions(img);
        goto done;
    }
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
    if (img->thumbnailPixels) {
        free(img->thumbnailPixels);
        img->thumbnailPixels = NULL;
    }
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
    ColorTransform color;
    bool warning;
} PNGState;

static void pngFailure(png_structp png, png_const_charp message)
{
    fprintf(stderr, "PNG decode error: %s\n", message);
    png_longjmp(png, 1);
}

static void pngWarning(png_structp png, png_const_charp message)
{
    (void)message;
    PNGState *state = png_get_error_ptr(png);
    if (state)
        state->warning = true;
}

static bool readPNG(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
{
    PNGState *state = calloc(1, sizeof(*state));
    volatile bool success = false;
    if (!state) {
        fprintf(stderr, "Unable to allocate memory for PNG decoder\n");
        return false;
    }
    state->png = png_create_read_struct(PNG_LIBPNG_VER_STRING, state, pngFailure, pngWarning);
    if (!state->png)
        goto cleanup;
    if (setjmp(png_jmpbuf(state->png)))
        goto cleanup;
    state->info = png_create_info_struct(state->png);
    if (!state->info)
        png_error(state->png, "Unable to allocate PNG metadata");
    png_init_io(state->png, fp);
    if (img->autoOrient || img->colorManaged) {
        png_set_chunk_malloc_max(state->png, 64u * 1024u * 1024u);
        png_set_chunk_cache_max(state->png, 1000);
    }
    png_read_info(state->png, state->info);
    if (state->warning && (img->autoOrient || img->colorManaged)) {
        fprintf(stderr, "Invalid PNG metadata in '%s'\n", filename);
        goto cleanup;
    }
    img->width = png_get_image_width(state->png, state->info);
    img->height = png_get_image_height(state->png, state->info);
    if (img->autoOrient) {
        img->orientation = 1;
        png_uint_32 exifSize = 0;
        png_bytep exif = NULL;
        if (png_get_eXIf_1(state->png, state->info, &exifSize, &exif)) {
            if (!exifOrientation(exif, exifSize, &img->orientation)) {
                fprintf(stderr, "Invalid PNG EXIF orientation\n");
                goto cleanup;
            }
        }
    }
    if (!prepareOrientation(img))
        goto cleanup;
    if (img->colorManaged) {
        png_charp profileName = NULL;
        int compression = 0;
        png_bytep profile = NULL;
        png_uint_32 profileSize = 0;
        double gammaValue = 0.0;
        int intent = INTENT_RELATIVE_COLORIMETRIC;
        double whiteX = 0.0, whiteY = 0.0;
        double redX = 0.0, redY = 0.0, greenX = 0.0, greenY = 0.0;
        double blueX = 0.0, blueY = 0.0;
        bool hasChromaticities = png_get_cHRM(
            state->png, state->info, &whiteX, &whiteY, &redX, &redY,
            &greenX, &greenY, &blueX, &blueY) != 0;
        if (png_get_iCCP(state->png, state->info, &profileName, &compression,
                         &profile, &profileSize)) {
            (void)profileName;
            (void)compression;
            if (!startColorTransform(&state->color, profile, profileSize))
                goto cleanup;
        } else if (png_get_sRGB(state->png, state->info, &intent)) {
            if (hasChromaticities &&
                (!isSRGBChromaticity(whiteX, whiteY, 0.3127, 0.3290) ||
                 !isSRGBChromaticity(redX, redY, 0.6400, 0.3300) ||
                 !isSRGBChromaticity(greenX, greenY, 0.3000, 0.6000) ||
                 !isSRGBChromaticity(blueX, blueY, 0.1500, 0.0600))) {
                fprintf(stderr, "Conflicting PNG sRGB and cHRM metadata\n");
                goto cleanup;
            }
            if (!startColorTransform(&state->color, NULL, 0))
                goto cleanup;
        } else if (png_get_gAMA(state->png, state->info, &gammaValue)) {
            cmsCIExyY whitePoint = {whiteX, whiteY, 1.0};
            cmsCIExyYTRIPLE chromaticities = {
                {redX, redY, 1.0}, {greenX, greenY, 1.0}, {blueX, blueY, 1.0}
            };
            state->color.input = gammaProfile(
                gammaValue, hasChromaticities ? &whitePoint : NULL,
                hasChromaticities ? &chromaticities : NULL);
            state->color.output = cmsCreate_sRGBProfile();
            if (state->color.input && state->color.output) {
                state->color.transform8 = cmsCreateTransform(
                    state->color.input, TYPE_RGB_8, state->color.output, TYPE_RGB_8,
                    INTENT_RELATIVE_COLORIMETRIC, 0);
                state->color.transform16 = cmsCreateTransform(
                    state->color.input, TYPE_RGB_16, state->color.output, TYPE_RGB_16,
                    INTENT_RELATIVE_COLORIMETRIC, 0);
            }
            if (!state->color.input || !state->color.output ||
                !state->color.transform8 || !state->color.transform16) {
                fprintf(stderr, "Invalid PNG gamma metadata\n");
                goto cleanup;
            }
        } else if (hasChromaticities) {
            fprintf(stderr, "PNG cHRM metadata without gAMA, iCCP, or sRGB is unsupported\n");
            goto cleanup;
        } else if (!startColorTransform(&state->color, NULL, 0)) {
            goto cleanup;
        }
    }
    if (dimensionsOnly) {
        success = true;
        goto cleanup;
    }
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
    if (!rowbytes || img->sourceWidth > SIZE_MAX / pixelbytes ||
        rowbytes != img->sourceWidth * pixelbytes ||
        img->sourceHeight > INT64_MAX / rowbytes) {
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
        for (size_t y = 0; y < img->sourceHeight; ++y) {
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
                for (size_t x = 0; x < img->sourceWidth; ++x) {
                    uint32_t samples[4];
                    for (size_t c = 0; c < 4; ++c) {
                        size_t offset = x * pixelbytes + c * (pixelbytes / 4);
                        samples[c] = pixelbytes == 8 ?
                            ((uint32_t)state->row[offset] << 8) | state->row[offset + 1] :
                            state->row[offset];
                    }
                    uint32_t rgb[3] = {samples[0], samples[1], samples[2]};
                    if (depth == 16)
                        transformPixel16(&state->color, rgb);
                    else
                        transformPixel8(&state->color, rgb);
                    for (size_t c = 0; c < 3; ++c)
                        samples[c] = rgb[c];
                    for (size_t c = 0; c < 3; ++c)
                        samples[c] = (samples[c] * samples[3] +
                                      (uint32_t)img->maxValue * ((uint32_t)img->maxValue - samples[3]) +
                                      (uint32_t)img->maxValue / 2) / (uint32_t)img->maxValue;
                    if (!stagePixelAt(img, x, y, samples[0], samples[1], samples[2]))
                        goto cleanup;
                }
            }
        }
    }
    png_read_end(state->png, state->info);
    if (state->warning && (img->autoOrient || img->colorManaged)) {
        fprintf(stderr, "Invalid PNG metadata in '%s'\n", filename);
        goto cleanup;
    }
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
    closeColorTransform(&state->color);
    free(state);
    return success;
}

static bool readMPO(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
{
    unsigned char *data = NULL;
    size_t size = 0, capacity = 0;
    unsigned char chunk[16384];
    for (;;) {
        size_t count = fread(chunk, 1, sizeof(chunk), fp);
        if (count > SIZE_MAX - size) {
            fprintf(stderr, "MPO image is too large\n");
            free(data);
            return false;
        }
        if (size + count > capacity) {
            size_t next = capacity ? capacity : sizeof(chunk);
            while (next < size + count) {
                if (next > SIZE_MAX / 2) { next = size + count; break; }
                next *= 2;
            }
            if (next > 512u * 1024u * 1024u) {
                fprintf(stderr, "MPO image exceeds the 512 MiB native input limit\n");
                free(data);
                return false;
            }
            unsigned char *larger = realloc(data, next);
            if (!larger) {
                fprintf(stderr, "Unable to allocate memory for MPO image\n");
                free(data);
                return false;
            }
            data = larger;
            capacity = next;
        }
        if (count) memcpy(data + size, chunk, count);
        size += count;
        if (count < sizeof(chunk)) {
            if (ferror(fp)) {
                reportImageReadError(fp, filename, "Error reading image");
                free(data);
                return false;
            }
            if (feof(fp)) break;
        }
    }
    if (size < 4 || data[0] != 0xff || data[1] != 0xd8) {
        fprintf(stderr, "Invalid MPO/JPEG image in '%s'\n", filename);
        free(data);
        return false;
    }

    size_t mpfSegment = 0;
    for (size_t pos = 2; pos + 4 <= size;) {
        if (data[pos] != 0xff) { pos++; continue; }
        if (pos + 2 > size) break;
        unsigned int marker = data[pos + 1];
        pos += 2;
        if (marker == 0xda || marker == 0xd9) break;
        if (pos + 2 > size) break;
        size_t segmentSize = ((size_t)data[pos] << 8) | data[pos + 1];
        if (segmentSize < 2 || pos + segmentSize > size) {
            fprintf(stderr, "Invalid or truncated MPO structure in '%s'\n", filename);
            free(data);
            return false;
        }
        if (marker == 0xe2 && segmentSize >= 6 &&
            memcmp(data + pos + 2, "MPF\0", 4) == 0) {
            mpfSegment = pos + 2;
            break;
        }
        pos += segmentSize;
    }
    if (!mpfSegment) {
        FILE *jpeg = fmemopen(data, size, "rb");
        if (!jpeg) {
            fprintf(stderr, "Unable to open JPEG frame from MPO container\n");
            free(data);
            return false;
        }
        bool success = readJPEG(jpeg, filename, img, dimensionsOnly);
        fclose(jpeg);
        free(data);
        return success;
    }

    size_t mpfPayloadSize = 0;
    for (size_t pos = 2; pos + 4 <= size;) {
        if (data[pos] != 0xff) { pos++; continue; }
        unsigned int marker = data[pos + 1]; pos += 2;
        if (marker == 0xda || marker == 0xd9) break;
        if (pos + 2 > size) break;
        size_t segmentSize = ((size_t)data[pos] << 8) | data[pos + 1];
        if (marker == 0xe2 && pos + segmentSize <= size &&
            memcmp(data + pos + 2, "MPF\0", 4) == 0) {
            mpfPayloadSize = segmentSize - 2;
            break;
        }
        pos += segmentSize;
    }
    unsigned char *mpf = data + mpfSegment;
    size_t mpfSize = mpfPayloadSize;
    if (mpfSize < 8 || memcmp(mpf, "MPF\0", 4) != 0) {
        fprintf(stderr, "Invalid MPO MPF header in '%s'\n", filename);
        free(data); return false;
    }
    bool little = mpf[4] == 'I' && mpf[5] == 'I';
    bool big = mpf[4] == 'M' && mpf[5] == 'M';
    if (!little && !big) {
        fprintf(stderr, "Invalid MPO MPF byte order in '%s'\n", filename);
        free(data); return false;
    }
#define MP16O(off) (little ? ((uint16_t)mpf[(off)] | ((uint16_t)mpf[(off)+1] << 8)) : \
                             ((uint16_t)mpf[(off)+1] | ((uint16_t)mpf[(off)] << 8)))
#define MP32O(off) (little ? ((uint32_t)mpf[(off)] | ((uint32_t)mpf[(off)+1] << 8) | \
                             ((uint32_t)mpf[(off)+2] << 16) | ((uint32_t)mpf[(off)+3] << 24)) : \
                             ((uint32_t)mpf[(off)+3] | ((uint32_t)mpf[(off)+2] << 8) | \
                              ((uint32_t)mpf[(off)+1] << 16) | ((uint32_t)mpf[(off)] << 24)))
    if (MP16O(6) != 42) {
        fprintf(stderr, "Invalid MPO MPF TIFF signature in '%s'\n", filename);
        free(data); return false;
    }
    uint32_t rootOffset = MP32O(8);
    if ((size_t)rootOffset > mpfSize - 4 || mpfSize - rootOffset < 2) {
        fprintf(stderr, "Invalid MPO MPF IFD offset in '%s'\n", filename);
        free(data); return false;
    }
    unsigned char *tiffBase = mpf;
    size_t baseOffset = 4;
    uint16_t entries = MP16O(baseOffset + rootOffset);
    uint32_t entryOffset = baseOffset + rootOffset + 2;
    if (entryOffset > mpfSize || entries > (mpfSize - entryOffset) / 12) {
        fprintf(stderr, "Invalid MPO MPF IFD in '%s'\n", filename);
        free(data); return false;
    }
    uint32_t mpEntryOffset = 0, mpEntryCount = 0;
    bool sawEntryTag = false;
    for (uint16_t i = 0; i < entries; ++i) {
        uint32_t off = entryOffset + i * 12;
        uint16_t tag = MP16O(off);
        uint16_t type = MP16O(off + 2);
        uint32_t count = MP32O(off + 4);
        if (tag == 0xb002) {
            if (type != 7 && type != 1) {
                fprintf(stderr, "Invalid MPO MP entry type in '%s'\n", filename);
                free(data); return false;
            }
            if (!count || (count % 16u) != 0) {
                fprintf(stderr, "Invalid or incomplete MPO MPF structure in '%s'\n", filename);
                free(data); return false;
            }
            sawEntryTag = true;
            mpEntryCount = count / 16u;
            mpEntryOffset = MP32O(off + 8);
        }
    }
#undef MP16O
#undef MP32O
    if (!sawEntryTag || !mpEntryCount || mpEntryOffset > mpfSize) {
        fprintf(stderr, "Invalid or incomplete MPO MPF structure in '%s'\n", filename);
        free(data); return false;
    }

    bool littleEntry = little;
    uint32_t selectedOffset = 0, selectedSize = 0;
    uint32_t nextSecondaryOffset = 0;
    bool selected = false;
    if (mpEntryOffset > mpfSize - 4u) {
        fprintf(stderr, "Invalid MPO MP entry table offset in '%s'\n", filename);
        free(data); return false;
    }
    uint32_t entryBase = 4u + mpEntryOffset;
    if (entryBase > mpfSize || mpEntryCount > (mpfSize - entryBase) / 16u) {
        fprintf(stderr, "Truncated MPO MP entry table in '%s'\n", filename);
        free(data); return false;
    }
    for (uint32_t i = 0; i < mpEntryCount; ++i) {
        uint32_t off = entryBase + i * 16u;
        if ((size_t)off > mpfSize || mpfSize - (size_t)off < 16u) {
            fprintf(stderr, "Truncated MPO MP entry table in '%s'\n", filename);
            free(data); return false;
        }
        uint32_t frameOffset = littleEntry ?
            ((uint32_t)tiffBase[off] | ((uint32_t)tiffBase[off+1] << 8) |
             ((uint32_t)tiffBase[off+2] << 16) | ((uint32_t)tiffBase[off+3] << 24)) :
            ((uint32_t)tiffBase[off+3] | ((uint32_t)tiffBase[off+2] << 8) |
             ((uint32_t)tiffBase[off+1] << 16) | ((uint32_t)tiffBase[off] << 24));
        uint32_t frameSize = littleEntry ?
            ((uint32_t)tiffBase[off+4] | ((uint32_t)tiffBase[off+5] << 8) |
             ((uint32_t)tiffBase[off+6] << 16) | ((uint32_t)tiffBase[off+7] << 24)) :
            ((uint32_t)tiffBase[off+7] | ((uint32_t)tiffBase[off+6] << 8) |
             ((uint32_t)tiffBase[off+5] << 16) | ((uint32_t)tiffBase[off+4] << 24));
        if ((size_t)frameOffset > size) {
            fprintf(stderr, "Invalid MPO JPEG frame bounds in '%s'\n", filename);
            free(data); return false;
        }
        if (frameSize && ((size_t)frameSize > size - (size_t)frameOffset)) {
            fprintf(stderr, "Invalid MPO JPEG frame bounds in '%s'\n", filename);
            free(data); return false;
        }
        if (i == 0) {
            selectedOffset = frameOffset;
            selectedSize = frameSize;
            selected = true;
        } else if (!nextSecondaryOffset && frameOffset > selectedOffset) {
            nextSecondaryOffset = frameOffset;
        }
    }
    if (selected && selectedSize == 0) {
        if (selectedOffset == 0 && nextSecondaryOffset > 0)
            selectedSize = nextSecondaryOffset;
        else if (selectedOffset == 0)
            selectedSize = size;
    }
    if (!selected || selectedOffset != 0 || (size_t)selectedSize < 4 ||
        (size_t)selectedSize > size - (size_t)selectedOffset ||
        data[selectedOffset] != 0xff ||
        data[selectedOffset + 1] != 0xd8) {
        fprintf(stderr, "Invalid MPO primary JPEG frame in '%s'\n", filename);
        free(data); return false;
    }
    FILE *jpeg = fmemopen(data + selectedOffset, selectedSize, "rb");
    if (!jpeg) {
        fprintf(stderr, "Unable to open MPO primary JPEG frame\n");
        free(data); return false;
    }
    bool success = readJPEG(jpeg, filename, img, dimensionsOnly);
    fclose(jpeg);
    free(data);
    return success;
}

typedef struct {
    struct jpeg_error_mgr base;
    jmp_buf jump;
} JPEGError;

typedef struct {
    struct jpeg_decompress_struct jpeg;
    JPEGError error;
    ColorTransform color;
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

static bool readJPEG(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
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
    if (img->autoOrient || img->colorManaged) {
        jpeg_save_markers(&state->jpeg, JPEG_APP0 + 1, 0xffff);
        jpeg_save_markers(&state->jpeg, JPEG_APP0 + 2, 0xffff);
    }
    jpeg_read_header(&state->jpeg, TRUE);
    unsigned char *icc = NULL;
    size_t iccSize = 0;
    unsigned char **iccParts = NULL;
    size_t *iccPartSizes = NULL;
    unsigned int iccCount = 0;
    bool metadataValid = true;
    if (img->autoOrient)
        img->orientation = 1;
    for (jpeg_saved_marker_ptr marker = state->jpeg.marker_list; marker; marker = marker->next) {
        if (img->autoOrient && marker->marker == JPEG_APP0 + 1 &&
            marker->data_length >= 6 && memcmp(marker->data, "Exif\0\0", 6) == 0) {
            unsigned int orientation;
            if (!exifOrientation(marker->data + 6, marker->data_length - 6, &orientation)) {
                fprintf(stderr, "Invalid JPEG EXIF orientation\n");
                metadataValid = false;
                break;
            }
            img->orientation = orientation;
        }
        if (img->colorManaged && marker->marker == JPEG_APP0 + 2 &&
            marker->data_length >= 12 && memcmp(marker->data, "ICC_PROFILE\0", 12) == 0) {
            if (marker->data_length < 14) {
                metadataValid = false;
                break;
            }
            unsigned int sequence = marker->data[12], count = marker->data[13];
            if (!sequence || !count || sequence > count ||
                (iccCount && iccCount != count)) {
                metadataValid = false;
                break;
            }
            if (!iccCount) {
                iccParts = calloc(count, sizeof(*iccParts));
                iccPartSizes = calloc(count, sizeof(*iccPartSizes));
                if (!iccParts || !iccPartSizes) {
                    metadataValid = false;
                    break;
                }
                iccCount = count;
            }
            if (iccParts[sequence - 1]) {
                metadataValid = false;
                break;
            }
            size_t partSize = marker->data_length - 14;
            iccParts[sequence - 1] = malloc(partSize ? partSize : 1);
            if (!iccParts[sequence - 1]) {
                metadataValid = false;
                break;
            }
            memcpy(iccParts[sequence - 1], marker->data + 14, partSize);
            iccPartSizes[sequence - 1] = partSize;
        }
    }
    if (metadataValid && iccCount) {
        for (unsigned int i = 0; i < iccCount; ++i) {
            if (!iccParts[i] || iccPartSizes[i] > SIZE_MAX - iccSize ||
                iccSize + iccPartSizes[i] > 64u * 1024u * 1024u) {
                metadataValid = false;
                break;
            }
            iccSize += iccPartSizes[i];
        }
        if (metadataValid && iccSize <= UINT32_MAX) {
            icc = malloc(iccSize ? iccSize : 1);
            if (!icc)
                metadataValid = false;
            else {
                size_t offset = 0;
                for (unsigned int i = 0; i < iccCount; ++i) {
                    memcpy(icc + offset, iccParts[i], iccPartSizes[i]);
                    offset += iccPartSizes[i];
                }
            }
        } else if (iccSize > UINT32_MAX) {
            metadataValid = false;
        }
    }
    for (unsigned int i = 0; i < iccCount; ++i)
        free(iccParts[i]);
    free(iccParts);
    free(iccPartSizes);
    if (!metadataValid) {
        fprintf(stderr, "Invalid JPEG metadata\n");
        free(icc);
        goto cleanup;
    }
    bool cmyk = state->jpeg.jpeg_color_space == JCS_CMYK ||
                state->jpeg.jpeg_color_space == JCS_YCCK;
    if (icc && (cmyk || state->jpeg.jpeg_color_space == JCS_GRAYSCALE)) {
        fprintf(stderr, "Unsupported JPEG ICC profile for grayscale or CMYK image\n");
        free(icc);
        goto cleanup;
    }
    state->jpeg.out_color_space = cmyk ? JCS_CMYK : JCS_RGB;
    img->width = state->jpeg.image_width;
    img->height = state->jpeg.image_height;
    img->maxValue = 255;
    if (!prepareOrientation(img)) {
        free(icc);
        goto cleanup;
    }
    if (img->colorManaged && !startColorTransform(&state->color, icc, iccSize)) {
        free(icc);
        goto cleanup;
    }
    free(icc);
    if (dimensionsOnly) {
        success = true;
        goto cleanup;
    }
    if (!startImage(img))
        goto cleanup;
    jpeg_start_decompress(&state->jpeg);
    size_t components = cmyk ? 4 : 3;
    if (img->sourceWidth > SIZE_MAX / components ||
        img->sourceWidth * components > UINT32_MAX) {
        fprintf(stderr, "Invalid JPEG row size\n");
        goto cleanup;
    }
    JSAMPARRAY row = (*state->jpeg.mem->alloc_sarray)
        ((j_common_ptr)&state->jpeg, JPOOL_IMAGE, (JDIMENSION)(img->sourceWidth * components), 1);
    while (state->jpeg.output_scanline < state->jpeg.output_height) {
        if (jpeg_read_scanlines(&state->jpeg, row, 1) != 1) {
            fprintf(stderr, "Error reading JPEG scanline\n");
            goto cleanup;
        }
        for (size_t x = 0; x < img->sourceWidth; ++x) {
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
            transformPixel8(&state->color, rgb);
            if (!stagePixelAt(img, x, state->jpeg.output_scanline - 1,
                              rgb[0], rgb[1], rgb[2]))
                goto cleanup;
        }
    }
    jpeg_finish_decompress(&state->jpeg);
    success = true;
cleanup:
    closeColorTransform(&state->color);
    if (state->created)
        jpeg_destroy_decompress(&state->jpeg);
    free(state);
    return success;
}

typedef struct {
    unsigned char *data;
    size_t size;
    size_t position;
} TIFFMemory;

static tsize_t tiffMemoryRead(thandle_t handle, void *buffer, tsize_t count)
{
    TIFFMemory *memory = (TIFFMemory *)handle;
    if (memory->position >= memory->size)
        return 0;
    size_t available = memory->size - memory->position;
    size_t take = (size_t)count < available ? (size_t)count : available;
    memcpy(buffer, memory->data + memory->position, take);
    memory->position += take;
    return (tsize_t)take;
}

static tsize_t tiffMemoryWrite(thandle_t handle, void *buffer, tsize_t count)
{
    (void)handle; (void)buffer; (void)count;
    return -1;
}

static toff_t tiffMemorySeek(thandle_t handle, toff_t offset, int whence)
{
    TIFFMemory *memory = (TIFFMemory *)handle;
    if (offset < 0 && whence == SEEK_SET)
        return (toff_t)-1;
    size_t base;
    if (whence == SEEK_SET) base = 0;
    else if (whence == SEEK_CUR) base = memory->position;
    else if (whence == SEEK_END) base = memory->size;
    else return (toff_t)-1;
    if (base > memory->size)
        return (toff_t)-1;
    if (offset < 0 && (uint64_t)(-offset) > base)
        return (toff_t)-1;
    if (offset >= 0) {
        size_t magnitude = (size_t)offset;
        if (magnitude > memory->size - base)
            return (toff_t)-1;
        base += magnitude;
    } else {
        if (offset == (toff_t)INT64_MIN)
            return (toff_t)-1;
        size_t magnitude = (size_t)(-offset);
        if (magnitude > base)
            return (toff_t)-1;
        base -= magnitude;
    }
    size_t next = base;
    if (next > memory->size)
        return (toff_t)-1;
    memory->position = next;
    return (toff_t)next;
}

static int tiffMemoryClose(thandle_t handle)
{
    (void)handle;
    return 0;
}

static toff_t tiffMemorySize(thandle_t handle)
{
    TIFFMemory *memory = (TIFFMemory *)handle;
    return (toff_t)memory->size;
}

static bool readTIFF(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
{
    unsigned char chunk[16384];
    unsigned char *data = NULL;
    size_t size = 0, capacity = 0;
    TIFF *tiff = NULL;
    uint32_t *rgba = NULL;
    ColorTransform color = {0};
    bool success = false;
    for (;;) {
        size_t count = fread(chunk, 1, sizeof(chunk), fp);
        if (count > SIZE_MAX - size) goto cleanup;
        if (size + count > capacity) {
            size_t next = capacity ? capacity : sizeof(chunk);
            while (next < size + count) {
                if (next > SIZE_MAX / 2) { next = size + count; break; }
                next *= 2;
            }
            if (next > 512u * 1024u * 1024u) {
                fprintf(stderr, "TIFF image exceeds the 512 MiB native input limit\n");
                goto cleanup;
            }
            unsigned char *larger = realloc(data, next);
            if (!larger) {
                fprintf(stderr, "Unable to allocate memory for TIFF image\n");
                goto cleanup;
            }
            data = larger; capacity = next;
        }
        if (count) memcpy(data + size, chunk, count);
        size += count;
        if (count < sizeof(chunk)) {
            if (ferror(fp)) { reportImageReadError(fp, filename, "Error reading image"); goto cleanup; }
            if (feof(fp)) break;
        }
    }
    TIFFMemory memory = {data, size, 0};
    tiff = TIFFClientOpen("input.tiff", "r", &memory, tiffMemoryRead,
                          tiffMemoryWrite, tiffMemorySeek, tiffMemoryClose,
                          tiffMemorySize, NULL, NULL);
    if (!tiff) {
        fprintf(stderr, "Invalid TIFF image in '%s'\n", filename);
        goto cleanup;
    }
    if (TIFFNumberOfDirectories(tiff) != 1) {
        fprintf(stderr, "Unsupported TIFF: multiple pages are not supported\n");
        goto cleanup;
    }
    if (TIFFIsTiled(tiff)) {
        fprintf(stderr, "Unsupported TIFF: tiled images are not supported\n");
        goto cleanup;
    }
    uint32_t width = 0, height = 0;
    uint16_t bits = 0, samples = 0, sampleFormat = 0, extra = 0, compression = 0, photometric = 0;
    uint16_t planar = 1;
    if (!TIFFGetField(tiff, TIFFTAG_IMAGEWIDTH, &width) ||
        !TIFFGetField(tiff, TIFFTAG_IMAGELENGTH, &height) ||
        !TIFFGetField(tiff, TIFFTAG_BITSPERSAMPLE, &bits) ||
        !TIFFGetField(tiff, TIFFTAG_SAMPLESPERPIXEL, &samples) ||
        !TIFFGetField(tiff, TIFFTAG_COMPRESSION, &compression) ||
        !TIFFGetField(tiff, TIFFTAG_PHOTOMETRIC, &photometric)) {
        fprintf(stderr, "Invalid TIFF image layout in '%s'\n", filename);
        goto cleanup;
    }
    if (TIFFGetField(tiff, TIFFTAG_SAMPLEFORMAT, &sampleFormat))
        ;
    else
        sampleFormat = 0;
    uint16_t extraCount = 0;
    uint16_t *extraTypes = NULL;
    if (TIFFGetField(tiff, TIFFTAG_EXTRASAMPLES, &extraCount, &extraTypes))
        extra = extraCount;
    else
        extra = 0;
    if (TIFFGetField(tiff, TIFFTAG_PLANARCONFIG, &planar))
        ;
    else
        planar = 1;
    if (planar != 1) {
        fprintf(stderr, "Unsupported TIFF: planar channel layouts are not supported\n");
        goto cleanup;
    }
    if (sampleFormat == 3 || sampleFormat == 4) {
        fprintf(stderr, "Unsupported TIFF: floating-point and exotic sample formats are not supported\n");
        goto cleanup;
    }
    if ((bits != 8 && bits != 16) ||
        (samples != 1 && samples != 2 && samples != 3 && samples != 4) ||
        (photometric != 0 && photometric != 1 && photometric != 2 && photometric != 3) ||
        extra > 1) {
        fprintf(stderr, "Unsupported TIFF channel layout: only 8/16-bit grayscale, RGB, palette, and one alpha/extra channel are supported\n");
        goto cleanup;
    }
    if (photometric == 3 && samples != 1) {
        fprintf(stderr, "Unsupported TIFF palette channel layout\n");
        goto cleanup;
    }
    if ((photometric == 0 || photometric == 1) && samples > 2) {
        fprintf(stderr, "Unsupported TIFF grayscale channel layout\n");
        goto cleanup;
    }
    if (photometric == 2 && (samples < 3 || samples > 4)) {
        fprintf(stderr, "Unsupported TIFF RGB channel layout\n");
        goto cleanup;
    }
    if (width == 0 || height == 0 || width > 50000000u || height > 50000000u ||
        (size_t)width * height > 50000000u) {
        fprintf(stderr, "TIFF image exceeds the 50 million pixel limit\n");
        goto cleanup;
    }
    img->sourceWidth = width;
    img->sourceHeight = height;
    img->width = width;
    img->height = height;
    img->maxValue = 255;
    img->orientation = 1;
    if (img->autoOrient) {
        uint16_t orientation = 1;
        if (TIFFGetField(tiff, TIFFTAG_ORIENTATION, &orientation))
            ;
        else
            orientation = 1;
        if (orientation < 1 || orientation > 8) {
            fprintf(stderr, "Invalid TIFF orientation metadata\n");
            goto cleanup;
        }
        img->orientation = orientation;
    }
    if (img->colorManaged) {
        void *profile = NULL;
        uint32_t profileSize = 0;
        if (TIFFGetField(tiff, TIFFTAG_ICCPROFILE, &profileSize, &profile) &&
            (!profile || profileSize == 0 || !startColorTransform(&color, profile, profileSize))) {
            fprintf(stderr, "Invalid TIFF ICC profile\n");
            goto cleanup;
        }
        if (!profile && !startColorTransform(&color, NULL, 0))
            goto cleanup;
    }
    if (!prepareOrientation(img) || !validImageDimensions(img))
        goto cleanup;
    if (dimensionsOnly) { success = true; goto cleanup; }
    if ((size_t)width * height > SIZE_MAX / sizeof(uint32_t)) {
        fprintf(stderr, "Unable to allocate TIFF raster: image is too large\n");
        goto cleanup;
    }
    rgba = (uint32_t *)malloc((size_t)width * height * sizeof(uint32_t));
    if (!rgba) {
        fprintf(stderr, "Unable to allocate TIFF raster\n");
        goto cleanup;
    }
    if (!TIFFReadRGBAImage(tiff, width, height, rgba, 0)) {
        fprintf(stderr, "Unable to decode TIFF image in '%s'\n", filename);
        goto cleanup;
    }
    if (img->thumbnailPath) {
        if (width * height > 50000000u) {
            fprintf(stderr, "TIFF image exceeds the thumbnail pixel limit\n");
            goto cleanup;
        }
        img->thumbnailWritten = writeHEIFThumbnail(img->thumbnailPath, img,
                                                    (const uint8_t *)rgba,
                                                    (size_t)width * 4, false, true, &color);
        success = img->thumbnailWritten;
        goto cleanup;
    }
    if (!startImage(img)) goto cleanup;
    for (size_t y = 0; y < img->sourceHeight; ++y) {
        for (size_t x = 0; x < img->sourceWidth; ++x) {
            uint32_t abgr = rgba[(img->sourceHeight - 1 - y) * width + x];
            uint32_t red = TIFFGetR(abgr), green = TIFFGetG(abgr), blue = TIFFGetB(abgr);
            uint32_t alpha = TIFFGetA(abgr);
            uint32_t rgb[3] = {red, green, blue};
            transformPixel8(&color, rgb);
            red = (rgb[0] * alpha + 255u * (255u - alpha) + 127u) / 255u;
            green = (rgb[1] * alpha + 255u * (255u - alpha) + 127u) / 255u;
            blue = (rgb[2] * alpha + 255u * (255u - alpha) + 127u) / 255u;
            if (!stagePixelAt(img, x, y, red, green, blue)) goto cleanup;
        }
    }
    success = true;
cleanup:
    free(rgba);
    if (tiff) TIFFClose(tiff);
    closeColorTransform(&color);
    free(data);
    return success;
}

static bool gifLZWDecode(const unsigned char *input, size_t inputSize,
                         unsigned minimumCodeSize, unsigned char *output,
                         size_t outputSize)
{
    unsigned clearCode = 1u << minimumCodeSize;
    unsigned endCode = clearCode + 1u;
    unsigned nextCode = endCode + 1u;
    unsigned codeSize = minimumCodeSize + 1u;
    unsigned prefixes[4096], suffixes[4096];
    unsigned char stack[4096];
    size_t bitPosition = 0, outputPosition = 0;
    bool sawEndCode = false;
    int oldCode = -1;
    while (bitPosition + codeSize <= inputSize * 8u) {
        unsigned code = 0;
        for (unsigned bit = 0; bit < codeSize; ++bit)
            code |= (unsigned)((input[(bitPosition + bit) / 8] >> ((bitPosition + bit) % 8)) & 1u) << bit;
        bitPosition += codeSize;
        if (code == clearCode) {
            codeSize = minimumCodeSize + 1u;
            nextCode = endCode + 1u;
            oldCode = -1;
            continue;
        }
        if (code == endCode) {
            sawEndCode = true;
            break;
        }
        if (oldCode < 0) {
            if (code >= 256u) return false;
            if (outputPosition >= outputSize) return false;
            output[outputPosition++] = (unsigned char)code;
            oldCode = (int)code;
            continue;
        }
        unsigned inCode = code;
        unsigned stackSize = 0;
        if (code >= nextCode) {
            if (code != nextCode) return false;
            stack[stackSize++] = (unsigned char)oldCode;
            inCode = (unsigned)oldCode;
        }
        while (inCode >= clearCode) {
            if (inCode >= 4096u || stackSize >= sizeof(stack)) return false;
            stack[stackSize++] = suffixes[inCode];
            inCode = prefixes[inCode];
        }
        stack[stackSize++] = (unsigned char)inCode;
        if (nextCode < 4096u) {
            prefixes[nextCode] = (unsigned)oldCode;
            suffixes[nextCode] = (unsigned char)inCode;
            ++nextCode;
            if (nextCode == (1u << codeSize) && codeSize < 12u)
                ++codeSize;
        }
        while (stackSize) {
            if (outputPosition >= outputSize) return false;
            output[outputPosition++] = stack[--stackSize];
        }
        oldCode = (int)code;
    }
    if (!sawEndCode)
        return false;
    if (oldCode >= 0 && outputPosition != outputSize)
        return false;
    return outputPosition == outputSize;
}

static bool readGIF(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
{
    unsigned char chunk[16384], *data = NULL;
    size_t size = 0, capacity = 0;
    unsigned char *rgba = NULL, *lzwData = NULL;
    ColorTransform color = {0};
    bool success = false;
    for (;;) {
        size_t count = fread(chunk, 1, sizeof(chunk), fp);
        if (count > SIZE_MAX - size) goto gifCleanup;
        if (size + count > capacity) {
            size_t next = capacity ? capacity : sizeof(chunk);
            while (next < size + count) {
                if (next > SIZE_MAX / 2) { next = size + count; break; }
                next *= 2;
            }
            if (next > 512u * 1024u * 1024u) {
                fprintf(stderr, "GIF image exceeds the 512 MiB native input limit\n");
                goto gifCleanup;
            }
            unsigned char *larger = realloc(data, next);
            if (!larger) { fprintf(stderr, "Unable to allocate memory for GIF image\n"); goto gifCleanup; }
            data = larger; capacity = next;
        }
        if (count) memcpy(data + size, chunk, count);
        size += count;
        if (count < sizeof(chunk)) {
            if (ferror(fp)) { reportImageReadError(fp, filename, "Error reading image"); goto gifCleanup; }
            if (feof(fp)) break;
        }
    }
    if (size < 13 || (memcmp(data, "GIF87a", 6) != 0 && memcmp(data, "GIF89a", 6) != 0)) {
        fprintf(stderr, "Invalid GIF image in '%s'\n", filename);
        goto gifCleanup;
    }
    uint16_t width = (uint16_t)data[6] | ((uint16_t)data[7] << 8);
    uint16_t height = (uint16_t)data[8] | ((uint16_t)data[9] << 8);
    uint8_t packed = data[10];
    if (!width || !height || (size_t)width * height > 50000000u) {
        fprintf(stderr, "GIF image exceeds the 50 million pixel limit or has invalid dimensions\n");
        goto gifCleanup;
    }
    size_t pos = 13;
    unsigned char *globalPalette = NULL;
    size_t globalPaletteSize = 0;
    if (packed & 0x80) {
        globalPaletteSize = 3u * (1u << ((packed & 7u) + 1u));
        if (pos + globalPaletteSize > size) { fprintf(stderr, "Truncated GIF palette in '%s'\n", filename); goto gifCleanup; }
        globalPalette = data + pos;
        pos += globalPaletteSize;
    }
    int transparentIndex = -1;
    bool sawImage = false;
    unsigned char localPacked = 0;
    unsigned char *palette = globalPalette;
    size_t paletteSize = globalPaletteSize;
    unsigned char *interlaceDescriptor = NULL;
    size_t imageLeft = 0, imageTop = 0, imageWidth = 0, imageHeight = 0;
    bool interlace = false;
    rgba = (unsigned char *)malloc((size_t)width * height * 4);
    if (!rgba) { fprintf(stderr, "Unable to allocate GIF raster\n"); goto gifCleanup; }
    for (size_t i = 0; i < (size_t)width * height * 4; i += 4) {
        rgba[i] = rgba[i + 1] = rgba[i + 2] = rgba[i + 3] = 255;
    }
    for (; pos < size;) {
        uint8_t block = data[pos++];
        if (block == 0x3b) break;
        if (block == 0x21) {
            if (pos >= size) { fprintf(stderr, "Truncated GIF extension in '%s'\n", filename); goto gifCleanup; }
            uint8_t label = data[pos++];
            if (label == 0xf9) {
                if (pos + 1 >= size) { fprintf(stderr, "Truncated GIF graphics control extension\n"); goto gifCleanup; }
                uint8_t blockSize = data[pos++];
                if (blockSize != 4 || pos + blockSize > size) { fprintf(stderr, "Invalid GIF graphics control extension\n"); goto gifCleanup; }
                uint8_t gcePacked = data[pos];
                if (gcePacked & 1) transparentIndex = data[pos + 3];
                pos += blockSize;
                if (pos < size && data[pos] == 0) pos++;
            } else {
                while (pos < size) {
                    uint8_t subSize = data[pos++];
                    if (!subSize) break;
                    if (pos + subSize > size) { fprintf(stderr, "Truncated GIF extension in '%s'\n", filename); goto gifCleanup; }
                    pos += subSize;
                }
            }
            continue;
        }
        if (block != 0x2c) { fprintf(stderr, "Invalid GIF block in '%s'\n", filename); goto gifCleanup; }
        if (sawImage) {
            fprintf(stderr, "Animated GIF images are not supported: more than one image block/frame is present\n");
            goto gifCleanup;
        }
        sawImage = true;
        if (pos + 9 > size) { fprintf(stderr, "Truncated GIF image descriptor in '%s'\n", filename); goto gifCleanup; }
        imageLeft = data[pos] | ((size_t)data[pos+1] << 8); pos += 2;
        imageTop = data[pos] | ((size_t)data[pos+1] << 8); pos += 2;
        imageWidth = data[pos] | ((size_t)data[pos+1] << 8); pos += 2;
        imageHeight = data[pos] | ((size_t)data[pos+1] << 8); pos += 2;
        localPacked = data[pos++];
        interlace = (localPacked & 0x40) != 0;
        if (imageLeft + imageWidth > width || imageTop + imageHeight > height || !imageWidth || !imageHeight) {
            fprintf(stderr, "Invalid GIF image dimensions in '%s'\n", filename); goto gifCleanup;
        }
        if (localPacked & 0x80) {
            paletteSize = 3u * (1u << ((localPacked & 7u) + 1u));
            if (pos + paletteSize > size) { fprintf(stderr, "Truncated GIF local palette in '%s'\n", filename); goto gifCleanup; }
            palette = data + pos; pos += paletteSize;
        } else if (!paletteSize) {
            fprintf(stderr, "GIF image has no palette in '%s'\n", filename); goto gifCleanup;
        }
        if (pos >= size) { fprintf(stderr, "Truncated GIF LZW data in '%s'\n", filename); goto gifCleanup; }
        uint8_t minimumCodeSize = data[pos++];
        if (minimumCodeSize < 2 || minimumCodeSize > 8) { fprintf(stderr, "Invalid GIF LZW minimum code size\n"); goto gifCleanup; }
        size_t lzwSize = 0;
        free(lzwData);
        lzwData = NULL;
        for (;;) {
            if (pos >= size) { fprintf(stderr, "Truncated GIF LZW data in '%s'\n", filename); goto gifCleanup; }
            uint8_t subSize = data[pos++];
            if (!subSize) break;
            if (subSize > SIZE_MAX - lzwSize || pos + subSize > size) {
                fprintf(stderr, "Truncated GIF LZW data in '%s'\n", filename); goto gifCleanup;
            }
            unsigned char *larger = realloc(lzwData, lzwSize + subSize);
            if (!larger) { fprintf(stderr, "Unable to allocate GIF LZW data\n"); goto gifCleanup; }
            lzwData = larger;
            memcpy(lzwData + lzwSize, data + pos, subSize);
            lzwSize += subSize;
            pos += subSize;
        }
        if (!lzwSize) { fprintf(stderr, "Invalid GIF LZW data in '%s'\n", filename); goto gifCleanup; }
        size_t pixelCount = imageWidth * imageHeight;
        unsigned char *indices = malloc(pixelCount);
        if (!indices) { fprintf(stderr, "Unable to allocate GIF pixels\n"); goto gifCleanup; }
        if (!gifLZWDecode(lzwData, lzwSize, minimumCodeSize, indices, pixelCount)) {
            free(indices);
            fprintf(stderr, "Invalid GIF LZW/palette data in '%s'\n", filename);
            goto gifCleanup;
        }
        static const size_t passStarts[4] = {0, 4, 2, 1};
        static const size_t passSteps[4] = {8, 8, 4, 2};
        size_t index = 0;
        for (size_t pass = 0; pass < (interlace ? 4u : 1u); ++pass) {
            size_t y = interlace ? passStarts[pass] : 0;
            size_t step = interlace ? passSteps[pass] : 1;
            for (; y < imageHeight; y += step) {
                for (size_t x = 0; x < imageWidth; ++x) {
                    if (index >= pixelCount) { free(indices); fprintf(stderr, "Invalid GIF LZW data\n"); goto gifCleanup; }
                    unsigned paletteIndex = indices[index++];
                    if (paletteIndex * 3u + 2u >= paletteSize) {
                        free(indices);
                        fprintf(stderr, "Invalid GIF palette index in '%s'\n", filename);
                        goto gifCleanup;
                    }
                    size_t canvasX = imageLeft + x, canvasY = imageTop + y;
                    size_t canvasIndex = (canvasY * width + canvasX) * 4;
                    rgba[canvasIndex] = palette[paletteIndex * 3u];
                    rgba[canvasIndex + 1] = palette[paletteIndex * 3u + 1u];
                    rgba[canvasIndex + 2] = palette[paletteIndex * 3u + 2u];
                    rgba[canvasIndex + 3] = (int)paletteIndex == transparentIndex ? 0u : 255u;
                }
            }
        }
        if (index != pixelCount) {
            free(indices);
            fprintf(stderr, "Truncated GIF image data in '%s'\n", filename);
            goto gifCleanup;
        }
        free(indices);
        (void)interlaceDescriptor;
    }
    if (!sawImage) { fprintf(stderr, "GIF contains no image block in '%s'\n", filename); goto gifCleanup; }

    img->width = width; img->height = height; img->sourceWidth = width; img->sourceHeight = height;
    img->maxValue = 255; img->orientation = 1;
    if (img->colorManaged && !startColorTransform(&color, NULL, 0)) goto gifCleanup;
    if (!prepareOrientation(img) || !validImageDimensions(img)) goto gifCleanup;
    if (dimensionsOnly) { success = true; goto gifCleanup; }
    if (img->thumbnailPath) {
        img->thumbnailWritten = writeHEIFThumbnail(img->thumbnailPath, img, rgba,
                                                    (size_t)width * 4, false, false, &color);
        success = img->thumbnailWritten;
        goto gifCleanup;
    }

    if (!startImage(img)) goto gifCleanup;
    for (size_t y = 0; y < height; ++y) {
        for (size_t x = 0; x < width; ++x) {
            size_t i = (y * width + x) * 4;
            uint32_t alpha = rgba[i + 3], rgb[3] = {rgba[i], rgba[i + 1], rgba[i + 2]};
            transformPixel8(&color, rgb);
            uint32_t red = (rgb[0] * alpha + 255u * (255u - alpha) + 127u) / 255u;
            uint32_t green = (rgb[1] * alpha + 255u * (255u - alpha) + 127u) / 255u;
            uint32_t blue = (rgb[2] * alpha + 255u * (255u - alpha) + 127u) / 255u;
            if (!stagePixelAt(img, x, y, red, green, blue)) goto gifCleanup;
        }
    }
    success = true;

gifCleanup:
    free(lzwData);
    free(rgba);
    closeColorTransform(&color);
    free(data);
    return success;
}

static bool readWebP(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
{
    unsigned char chunk[8192];
    unsigned char *encoded = NULL;
    size_t size = 0, capacity = 0;
    unsigned char *rgba = NULL;
    WebPDemuxer *demux = NULL;
    ColorTransform color = {0};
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
    if (img->autoOrient || img->colorManaged) {
        WebPData data = {encoded, size};
        demux = WebPDemux(&data);
        if (!demux) {
            fprintf(stderr, "Invalid WebP metadata in '%s'\n", filename);
            goto cleanup;
        }
        if (img->autoOrient) {
            WebPChunkIterator iterator;
            img->orientation = 1;
            if (WebPDemuxGetChunk(demux, "EXIF", 1, &iterator)) {
                const unsigned char *exif = iterator.chunk.bytes;
                size_t exifSize = iterator.chunk.size;
                if (exifSize > 16u * 1024u * 1024u) {
                    WebPDemuxReleaseChunkIterator(&iterator);
                    fprintf(stderr, "WebP EXIF metadata is too large\n");
                    goto cleanup;
                }
                if (exifSize >= 6 && memcmp(exif, "Exif\0\0", 6) == 0) {
                    exif += 6;
                    exifSize -= 6;
                }
                bool valid = exifOrientation(exif, exifSize, &img->orientation);
                WebPDemuxReleaseChunkIterator(&iterator);
                if (!valid) {
                    fprintf(stderr, "Invalid WebP EXIF orientation\n");
                    goto cleanup;
                }
            }
        }
        if (img->colorManaged) {
            WebPChunkIterator iterator;
            if (WebPDemuxGetChunk(demux, "ICCP", 1, &iterator)) {
                bool valid;
                if (iterator.chunk.size > 64u * 1024u * 1024u) {
                    fprintf(stderr, "WebP ICC profile is too large\n");
                    valid = false;
                } else {
                    valid = startColorTransform(&color, iterator.chunk.bytes,
                                                iterator.chunk.size);
                }
                WebPDemuxReleaseChunkIterator(&iterator);
                if (!valid)
                    goto cleanup;
            } else if (!startColorTransform(&color, NULL, 0)) {
                goto cleanup;
            }
        }
    } else {
        img->orientation = 1;
    }
    if (!prepareOrientation(img))
        goto cleanup;
    if (dimensionsOnly) {
        success = true;
        goto cleanup;
    }
    if (!startImage(img))
        goto cleanup;

    int decodedWidth, decodedHeight;
    rgba = WebPDecodeRGBA(encoded, size, &decodedWidth, &decodedHeight);
    if (!rgba || decodedWidth != (int)img->sourceWidth ||
        decodedHeight != (int)img->sourceHeight) {
        fprintf(stderr, "Unable to decode WebP image '%s'\n", filename);
        goto cleanup;
    }
    for (size_t y = 0; y < img->sourceHeight; ++y) {
      for (size_t x = 0; x < img->sourceWidth; ++x) {
        const unsigned char *pixel = rgba + (y * img->sourceWidth + x) * 4;
        uint32_t alpha = pixel[3];
        uint32_t rgb[3] = {pixel[0], pixel[1], pixel[2]};
        transformPixel8(&color, rgb);
        uint32_t red = (rgb[0] * alpha + 255u * (255u - alpha) + 127u) / 255u;
        uint32_t green = (rgb[1] * alpha + 255u * (255u - alpha) + 127u) / 255u;
        uint32_t blue = (rgb[2] * alpha + 255u * (255u - alpha) + 127u) / 255u;
        if (!stagePixelAt(img, x, y, red, green, blue))
            goto cleanup;
      }
    }
    success = true;

cleanup:
    if (rgba)
        WebPFree(rgba);
    if (demux)
        WebPDemuxDelete(demux);
    closeColorTransform(&color);
    free(encoded);
    return success;
}

static bool heifItemUsesHEVC(const heif_context *context, heif_item_id item,
                             unsigned int depth, size_t *remaining)
{
    if (!remaining || !*remaining)
        return false;
    --*remaining;
    uint32_t type = heif_item_get_item_type(context, item);
    if (type == heif_fourcc('h', 'v', 'c', '1'))
        return true;
    if (depth >= 64 || (type != heif_fourcc('g', 'r', 'i', 'd') &&
                        type != heif_fourcc('i', 'd', 'e', 'n') &&
                        type != heif_fourcc('i', 'o', 'v', 'l')))
        return false;
    for (int index = 0; index < INT_MAX; ++index) {
        uint32_t referenceType;
        heif_item_id *references = NULL;
        size_t count = heif_context_get_item_references(context, item, index,
                                                         &referenceType, &references);
        if (!count) {
            if (references)
                heif_release_item_references(context, &references);
            break;
        }
        if (!references)
            return false;
        if (referenceType == heif_fourcc('d', 'i', 'm', 'g')) {
            for (size_t child = 0; child < count; ++child) {
                if (heifItemUsesHEVC(context, references[child], depth + 1, remaining)) {
                    heif_release_item_references(context, &references);
                    return true;
                }
            }
        }
        heif_release_item_references(context, &references);
    }
    return false;
}

static bool heifItemUsesAV1(const heif_context *context, heif_item_id item,
                            unsigned int depth, size_t *remaining)
{
    if (!remaining || !*remaining)
        return false;
    --*remaining;
    uint32_t type = heif_item_get_item_type(context, item);
    if (type == heif_fourcc('a', 'v', '0', '1'))
        return true;
    if (depth >= 64 || (type != heif_fourcc('g', 'r', 'i', 'd') &&
                        type != heif_fourcc('i', 'd', 'e', 'n') &&
                        type != heif_fourcc('i', 'o', 'v', 'l')))
        return false;
    for (int index = 0; index < INT_MAX; ++index) {
        uint32_t referenceType;
        heif_item_id *references = NULL;
        size_t count = heif_context_get_item_references(context, item, index,
                                                         &referenceType, &references);
        if (!count) {
            if (references)
                heif_release_item_references(context, &references);
            break;
        }
        if (!references)
            return false;
        if (referenceType == heif_fourcc('d', 'i', 'm', 'g')) {
            for (size_t child = 0; child < count; ++child) {
                if (heifItemUsesAV1(context, references[child], depth + 1, remaining)) {
                    heif_release_item_references(context, &references);
                    return true;
                }
            }
        }
        heif_release_item_references(context, &references);
    }
    return false;
}

static bool readHEIF(FILE *fp, const char *filename, Image *img, bool dimensionsOnly)
{
    unsigned char chunk[8192], *encoded = NULL, *metadata = NULL, *profile = NULL;
    size_t size = 0, capacity = 0;
    heif_context *context = NULL;
    heif_image_handle *handle = NULL;
    heif_image *decoded = NULL;
    heif_decoding_options *options = NULL;
    heif_color_profile_nclx *nclx = NULL;
    ColorTransform color = {0};
    bool success = false, hasICC = false, isAVIF = false;
    struct heif_error error;

    for (;;) {
        size_t count = fread(chunk, 1, sizeof(chunk), fp);
        if (count > SIZE_MAX - size) {
            fprintf(stderr, "HEIF image is too large\n");
            goto cleanup;
        }
        if (size + count > capacity) {
            size_t next = capacity ? capacity : sizeof(chunk);
            while (next < size + count) {
                if (next > SIZE_MAX / 2) {
                    next = size + count;
                    break;
                }
                next *= 2;
            }
            unsigned char *larger = realloc(encoded, next);
            if (!larger) {
                fprintf(stderr, "Unable to allocate memory for HEIF image\n");
                goto cleanup;
            }
            encoded = larger;
            capacity = next;
        }
        if (count)
            memcpy(encoded + size, chunk, count);
        size += count;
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
    if (size < 12 || memcmp(encoded + 4, "ftyp", 4) != 0) {
        fprintf(stderr, "Invalid image format in '%s'\n", filename);
        goto cleanup;
    }
    uint64_t boxSize64 = (uint64_t)encoded[0] << 24 |
                         (uint64_t)encoded[1] << 16 |
                         (uint64_t)encoded[2] << 8 |
                         (uint64_t)encoded[3];
    size_t boxSize;
    size_t brandStart;
    if (boxSize64 == 1) {
        if (size < 16)
            goto cleanup;
        boxSize64 = (uint64_t)encoded[8] << 56 | (uint64_t)encoded[9] << 48 |
                    (uint64_t)encoded[10] << 40 | (uint64_t)encoded[11] << 32 |
                    (uint64_t)encoded[12] << 24 | (uint64_t)encoded[13] << 16 |
                    (uint64_t)encoded[14] << 8 | (uint64_t)encoded[15];
        brandStart = 16;
    } else {
        brandStart = 8;
    }
    if (boxSize64 == 0)
        boxSize64 = size;
    if (boxSize64 < 16 || boxSize64 > size)
        goto cleanup;
    boxSize = (size_t)boxSize64;
    if (boxSize - brandStart >= 4 &&
        ((memcmp(encoded + brandStart, "avif", 4) == 0) ||
         (memcmp(encoded + brandStart, "avis", 4) == 0)))
        isAVIF = true;
    for (size_t brandOffset = brandStart + 8;
         brandOffset + 4 <= boxSize; brandOffset += 4) {
        if (memcmp(encoded + brandOffset, "avif", 4) == 0 ||
            memcmp(encoded + brandOffset, "avis", 4) == 0)
            isAVIF = true;
    }
    context = heif_context_alloc();
    if (!context) {
        fprintf(stderr, "Unable to allocate %s decoder\n", isAVIF ? "AVIF" : "HEIF");
        goto cleanup;
    }
    error = heif_context_read_from_memory_without_copy(context, encoded, size, NULL);
    if (error.code != heif_error_Ok) {
        fprintf(stderr, "Invalid %s image in '%s': %s\n", isAVIF ? "AVIF" : "HEIF", filename, error.message);
        goto cleanup;
    }
    if (isAVIF && heif_context_has_sequence(context)) {
        fprintf(stderr, "AVIF sequence is not supported; only a designated primary still image is accepted: '%s'\n", filename);
        goto cleanup;
    }
    error = heif_context_get_primary_image_handle(context, &handle);
    if (error.code != heif_error_Ok || !handle) {
        if (heif_context_has_sequence(context)) {
            fprintf(stderr, "%s sequence has no primary still image: '%s'\n", isAVIF ? "AVIF" : "HEIF", filename);
        } else {
            fprintf(stderr, "Unable to read %s primary still image: %s\n", isAVIF ? "AVIF" : "HEIF", error.message);
        }
        goto cleanup;
    }
    int numberOfItems = heif_context_get_number_of_items(context);
    size_t remaining = numberOfItems > 0 ? (size_t)numberOfItems : 0;
    if (isAVIF) {
        if (!heifItemUsesAV1(context, heif_image_handle_get_item_id(handle), 0, &remaining)) {
            fprintf(stderr, "Unsupported AVIF primary image codec; AV1 is required and HEVC is required for HEIF only\n");
            goto cleanup;
        }
    } else if (!heifItemUsesHEVC(context, heif_image_handle_get_item_id(handle), 0, &remaining)) {
        fprintf(stderr, "Unsupported HEIF codec; HEVC is required\n");
        goto cleanup;
    }
    int width = img->autoOrient ? heif_image_handle_get_width(handle) :
                                 heif_image_handle_get_ispe_width(handle);
    int height = img->autoOrient ? heif_image_handle_get_height(handle) :
                                  heif_image_handle_get_ispe_height(handle);
    if (width <= 0 || height <= 0) {
        fprintf(stderr, "Invalid %s image size\n", isAVIF ? "AVIF" : "HEIF");
        goto cleanup;
    }
    img->width = (size_t)width;
    img->height = (size_t)height;
    img->maxValue = 255;
    img->orientation = 1;
    if (img->autoOrient) {
        int count = heif_image_handle_get_number_of_metadata_blocks(handle, "Exif");
        if (count > 1) {
            fprintf(stderr, "Invalid HEIF EXIF orientation: multiple EXIF blocks\n");
            goto cleanup;
        }
        if (count == 1) {
            heif_item_id id;
            if (heif_image_handle_get_list_of_metadata_block_IDs(handle, "Exif", &id, 1) != 1)
                goto invalidExif;
            size_t length = heif_image_handle_get_metadata_size(handle, id);
            if (length < 4 || length > 16u * 1024u * 1024u)
                goto invalidExif;
            metadata = malloc(length);
            if (!metadata) {
                fprintf(stderr, "Unable to allocate HEIF EXIF metadata\n");
                goto cleanup;
            }
            error = heif_image_handle_get_metadata(handle, id, metadata);
            if (error.code != heif_error_Ok)
                goto invalidExif;
            size_t offset = ((size_t)metadata[0] << 24) | ((size_t)metadata[1] << 16) |
                            ((size_t)metadata[2] << 8) | metadata[3];
            if (offset > length - 4 ||
                !exifOrientation(metadata + 4 + offset, length - 4 - offset,
                                 &img->orientation))
                goto invalidExif;
        }
        heif_item_id primary = heif_image_handle_get_item_id(handle);
        if (heif_item_get_properties_of_type(context, primary,
                heif_item_property_type_transform_rotation, NULL, 0) > 0 ||
            heif_item_get_properties_of_type(context, primary,
                heif_item_property_type_transform_mirror, NULL, 0) > 0)
            img->orientation = 1;
    }
    if (img->colorManaged) {
        size_t length = heif_image_handle_get_raw_color_profile_size(handle);
        heif_color_profile_type profileType = heif_image_handle_get_color_profile_type(handle);
        if (!length && (profileType == heif_color_profile_type_prof ||
                        profileType == heif_color_profile_type_rICC)) {
            fprintf(stderr, "Invalid HEIF ICC profile\n");
            goto cleanup;
        }
        if (length) {
            if (length > 64u * 1024u * 1024u) {
                fprintf(stderr, "HEIF ICC profile is too large\n");
                goto cleanup;
            }
            profile = malloc(length);
            if (!profile) {
                fprintf(stderr, "Unable to allocate HEIF ICC profile\n");
                goto cleanup;
            }
            error = heif_image_handle_get_raw_color_profile(handle, profile);
            if (error.code != heif_error_Ok || !startColorTransform(&color, profile, length)) {
                fprintf(stderr, "Invalid HEIF ICC profile\n");
                goto cleanup;
            }
            hasICC = true;
        }
        error = heif_image_handle_get_nclx_color_profile(handle, &nclx);
        if (error.code != heif_error_Ok && error.code != heif_error_Color_profile_does_not_exist) {
            fprintf(stderr, "Invalid HEIF color metadata: %s\n", error.message);
            goto cleanup;
        }
        if (nclx && !hasICC && !startHEIFColorTransform(&color, nclx))
            goto cleanup;
    }
    if (!prepareOrientation(img) || !validImageDimensions(img))
        goto cleanup;
    if (dimensionsOnly) {
        success = true;
        goto cleanup;
    }
    if (isAVIF) {
        if (!heif_have_decoder_for_format(heif_compression_AV1)) {
            fprintf(stderr, "AV1 decoder for AVIF is unavailable\n");
            goto cleanup;
        }
    } else if (!heif_have_decoder_for_format(heif_compression_HEVC)) {
        fprintf(stderr, "HEVC decoder for HEIF is unavailable\n");
        goto cleanup;
    }
    options = heif_decoding_options_alloc();
    if (!options) {
        fprintf(stderr, "Unable to allocate %s decoding options\n", isAVIF ? "AVIF" : "HEIF");
        goto cleanup;
    }
    options->ignore_transformations = !img->autoOrient;
    options->strict_decoding = 1;
    options->output_image_nclx_profile_passthrough = 1;
    error = heif_decode_image(handle, &decoded, heif_colorspace_RGB,
                              heif_chroma_interleaved_RGBA, options);
    if (error.code != heif_error_Ok || !decoded) {
        fprintf(stderr, "Unable to decode %s image '%s': %s\n", isAVIF ? "AVIF" : "HEIF", filename, error.message);
        goto cleanup;
    }
    size_t stride = 0;
    const uint8_t *pixels = heif_image_get_plane_readonly2(decoded, heif_channel_interleaved,
                                                            &stride);
    int decodedWidth = heif_image_get_width(decoded, heif_channel_interleaved);
    int decodedHeight = heif_image_get_height(decoded, heif_channel_interleaved);
    if (!pixels || decodedWidth <= 0 || decodedHeight <= 0 ||
        (size_t)decodedWidth != img->sourceWidth || (size_t)decodedHeight != img->sourceHeight ||
        img->sourceWidth > SIZE_MAX / 4 || stride < img->sourceWidth * 4 ||
        img->sourceHeight > SIZE_MAX / stride) {
        fprintf(stderr, "Invalid decoded %s image dimensions\n", isAVIF ? "AVIF" : "HEIF");
        goto cleanup;
    }
    if (img->thumbnailPath) {
        if (img->width * img->height > 50000000u) {
            fprintf(stderr, "HEIF image exceeds the thumbnail pixel limit\n");
            goto cleanup;
        }
        img->thumbnailWritten = writeHEIFThumbnail(img->thumbnailPath, img, pixels,
                                                    stride,
                                                    heif_image_is_premultiplied_alpha(decoded),
                                                    false, &color);
        success = img->thumbnailWritten;
        goto cleanup;
    }
    if (!startImage(img))
        goto cleanup;
    bool premultiplied = heif_image_is_premultiplied_alpha(decoded);
    for (size_t y = 0; y < img->sourceHeight; ++y) {
        for (size_t x = 0; x < img->sourceWidth; ++x) {
            const uint8_t *pixel = pixels + y * stride + x * 4;
            uint32_t alpha = pixel[3], rgb[3] = {pixel[0], pixel[1], pixel[2]};
            if (premultiplied && alpha) {
                for (size_t channel = 0; channel < 3; ++channel) {
                    rgb[channel] = (rgb[channel] * 255u + alpha / 2u) / alpha;
                    if (rgb[channel] > 255)
                        rgb[channel] = 255;
                }
            }
            transformPixel8(&color, rgb);
            for (size_t channel = 0; channel < 3; ++channel)
                rgb[channel] = (rgb[channel] * alpha + 255u * (255u - alpha) + 127u) / 255u;
            if (!stagePixelAt(img, x, y, rgb[0], rgb[1], rgb[2]))
                goto cleanup;
        }
    }
    success = true;
    goto cleanup;

invalidExif:
    fprintf(stderr, "Invalid HEIF EXIF orientation\n");
cleanup:
    free(profile);
    free(metadata);
    if (nclx)
        heif_nclx_color_profile_free(nclx);
    if (options)
        heif_decoding_options_free(options);
    if (decoded)
        heif_image_release(decoded);
    if (handle)
        heif_image_handle_release(handle);
    if (context)
        heif_context_free(context);
    closeColorTransform(&color);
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
                              const ToneMapping *tone, size_t block,
                              const CharacterPaletteEntry *palette, size_t paletteCount,
                              long double rowRatio, FILE *colors, bool paletteRange)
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
    long double colorCoverage = 1;
    if (colors && paletteRange) {
        uint32_t darkest = 0;
        for (size_t index = 0; index < paletteCount; ++index)
            if (palette[index].darkness > darkest)
                darkest = palette[index].darkness;
        colorCoverage = (long double)darkest / CHARACTER_PALETTE_MAX_DARKNESS;
    }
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
                for (size_t channel = 0; channel < 3; ++channel) {
                    target[channel] = colorResult[3 * x + channel] / (end - start);
                    if (paletteRange)
                        target[channel] = 1 - colorCoverage * (1 - target[channel]);
                }
                character = selectColorCharacter(target, palette, paletteCount, ink);
                for (size_t channel = 0; channel < 3; ++channel) {
                    bytes[2 * channel] = (unsigned char)(ink[channel] >> 8);
                    bytes[2 * channel + 1] = (unsigned char)ink[channel];
                }
                if (fwrite(bytes, sizeof(bytes), 1, colors) != 1) {
                    fprintf(stderr, "Error writing temporary color grid\n");
                    goto done;
                }
            } else {
                uint32_t darkness = tone->minDarkness +
                    (uint32_t)((tone->high - value) * (tone->maxDarkness - tone->minDarkness) /
                               (tone->high - tone->low) + 0.5L);
                character = selectMeasuredCharacter(darkness, palette, paletteCount);
            }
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
                       size_t block,
                       const CharacterPaletteEntry *palette, size_t paletteCount,
                       long double rowRatio, FILE *colors)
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
    success = writeScaledPixels(fp, filename, img, &tone, block, palette, paletteCount,
                                rowRatio, colors, paletteRange);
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
                 strcmp(magic, "ASCIIART-PALETTE") == 0;
    if (valid && version == 1) {
        fprintf(stderr,
                "Palette profile '%s' uses unsupported ASCIIART-PALETTE 1 format. "
                "Regenerate it with: python3 measure_palette.py --font-size 12 --dpi 300 "
                "--leading-em 1.2 --header character_palette.h\n",
                filename);
        fclose(fp);
        return false;
    }
    if (valid && version != 2) {
        fprintf(stderr, "Invalid palette profile '%s': expected ASCIIART-PALETTE 2\n", filename);
        fclose(fp);
        return false;
    }
    if (valid) {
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
                         const CharacterPaletteEntry **palette,
                         size_t *paletteCount, CharacterPaletteEntry *customPalette)
{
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
    fprintf(stderr, "Invalid charset '%s' (use balanced or measured)\n", preset);
    return false;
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
    if (argc >= 2 && strcmp(argv[1], "--normalize") == 0) {
        if (argc < 4) {
            fprintf(stderr, "Usage: %s --normalize <input_image> <output_ppm> "
                            "[--auto-orient] [--color-managed]\n", argv[0]);
            return 1;
        }
        Image img = {0};
        img.normalizedPath = argv[3];
        for (int i = 4; i < argc; ++i) {
            if (strcmp(argv[i], "--auto-orient") == 0 && !img.autoOrient)
                img.autoOrient = true;
            else if (strcmp(argv[i], "--color-managed") == 0 && !img.colorManaged)
                img.colorManaged = true;
            else {
                fprintf(stderr, "Invalid normalize option '%s'\n", argv[i]);
                return 1;
            }
        }
        bool success = readImage(argv[2], &img, false);
        if (img.normalized && fclose(img.normalized) != 0) {
            fprintf(stderr, "Unable to finish normalized image\n");
            success = false;
        }
        if (img.luminance && fclose(img.luminance) != 0)
            success = false;
        if (img.rgb && fclose(img.rgb) != 0)
            success = false;
        return success ? 0 : 1;
    }
    if (argc >= 2 && strcmp(argv[1], "--thumbnail") == 0) {
        Image img = {0};
        if (argc < 5 || !parsePositiveSize(argv[4], &img.thumbnailMaxEdge) ||
            img.thumbnailMaxEdge > 512) {
            fprintf(stderr, "Usage: %s --thumbnail <input_image> <output_png> MAX_EDGE "
                            "[--auto-orient] [--color-managed]\n", argv[0]);
            return 1;
        }
        img.thumbnailPath = argv[3];
        img.colorAware = true;
        for (int i = 5; i < argc; ++i) {
            if (strcmp(argv[i], "--auto-orient") == 0 && !img.autoOrient)
                img.autoOrient = true;
            else if (strcmp(argv[i], "--color-managed") == 0 && !img.colorManaged)
                img.colorManaged = true;
            else {
                fprintf(stderr, "Invalid thumbnail option '%s'\n", argv[i]);
                return 1;
            }
        }
        bool success = readImage(argv[2], &img, false);
        return success ? 0 : 1;
    }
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
        if (argc < 3) {
            fprintf(stderr, "Usage: %s --dimensions <input_image_file> "
                            "[--auto-orient] [--color-managed]\n", argv[0]);
            return 1;
        }
        Image img = {0};
        for (int i = 3; i < argc; ++i) {
            if (strcmp(argv[i], "--auto-orient") == 0 && !img.autoOrient)
                img.autoOrient = true;
            else if (strcmp(argv[i], "--color-managed") == 0 && !img.colorManaged)
                img.colorManaged = true;
            else {
                fprintf(stderr, "Invalid dimensions option '%s'\n", argv[i]);
                return 1;
            }
        }
        bool success = readImage(argv[2], &img, true);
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
                        "[--block-size N] [--charset balanced|measured | "
                        "--characters CHARS] [--palette FILE] "
                        "[--tone-map absolute|palette-range] [--invert] "
                        "[--auto-orient] [--color-managed]\n", argv[0]);
        return 1;
    }
    if (strcmp(argv[3], "0") != 0 && strcmp(argv[3], "1") != 0) {
        fprintf(stderr, "Error: contrast_flag must be 0 or 1\n");
        return 1;
    }
    size_t block = 1;
    bool blockSpecified = false;
    bool charsetSpecified = false, charactersSpecified = false, paletteSpecified = false;
    bool toneSpecified = false, paletteRange = false, invert = false;
    bool autoOrient = false, colorManaged = false;
    const char *charset = "balanced";
    const char *customCharacters = NULL;
    const char *paletteFilename = NULL;
    const char *colorFilename = NULL;
    for (int i = 4; i < argc; ++i) {
        if (strcmp(argv[i], "--invert") == 0 && !invert) {
            invert = true;
        } else if (strcmp(argv[i], "--auto-orient") == 0 && !autoOrient) {
            autoOrient = true;
        } else if (strcmp(argv[i], "--color-managed") == 0 && !colorManaged) {
            colorManaged = true;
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
    if (charsetSpecified && charactersSpecified) {
        fprintf(stderr, "--charset and --characters cannot be combined\n");
        return 1;
    }
    if (colorFilename && (!paletteSpecified ||
                          argv[3][0] != '0' || strcmp(colorFilename, argv[2]) == 0)) {
        fprintf(stderr, "--color-grid requires a palette and no contrast stretching\n");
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
    }

    const CharacterPaletteEntry *palette;
    size_t paletteCount;
    CharacterPaletteEntry customPalette[PRINTABLE_ASCII_COUNT];
    if (!buildPalette(charset, customCharacters, measured, measuredCount,
                      balanced, balancedCount, &palette, &paletteCount, customPalette))
        return 1;

    Image img = {.colorAware = colorFilename != NULL, .invert = invert,
                 .autoOrient = autoOrient, .colorManaged = colorManaged};
    bool success = readImage(argv[1], &img, false);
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
        success = writeImage(argv[2], &img, argv[3][0] == '1', paletteRange, block,
                             palette, paletteCount, rowRatio, colors);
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
