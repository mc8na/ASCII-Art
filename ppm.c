#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <math.h>
#include <ctype.h>
#include <stdint.h>
#include <string.h>

typedef struct {
     uint16_t red, green, blue;
} PPMPixel;

typedef struct {
    unsigned char c;
} TXTPixel;

typedef struct {
     size_t x, y;
     size_t maxValue;
     PPMPixel* data;
} PPMImage;

typedef struct {
    size_t x, y;
    TXTPixel* data;
} TXTImage;

char characters[] = {'`','.','-',':','|','+','x','=','X','#','@'};

bool contrast;

typedef enum {
    READ_OK,
    READ_INVALID,
    READ_TRUNCATED
} ReadResult;

ReadResult readHeaderNumber(FILE *fp, size_t *value)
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

bool readRasterSeparator(FILE *fp)
{
    int c = getc(fp);

    if (c == '#') {
        do {
            c = getc(fp);
        } while (c != EOF && c != '\n' && c != '\r');
    }
    return c != EOF && isspace((unsigned char)c);
}

ReadResult readSample(FILE *fp, size_t maxValue, uint16_t *value)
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

void reportImageReadError(FILE *fp, const char *filename, const char *message)
{
    if (ferror(fp))
        fprintf(stderr, "Error reading image '%s'\n", filename);
    else
        fprintf(stderr, "%s '%s'\n", message, filename);
}

PPMImage* readPPM(const char *filename)
{
    PPMImage *img = NULL;
    FILE *fp;
    int c;
    ReadResult result;
    
    //open PPM file for reading
    fp = fopen(filename, "rb");
    if (!fp) {
        fprintf(stderr, "Unable to open file '%s'\n", filename);
        return NULL;
    }

    //read image format
    if (getc(fp) != 'P' || getc(fp) != '6') {
         reportImageReadError(fp, filename, "Invalid image format (must be 'P6') in");
         goto fail;
    }
    c = getc(fp);
    if (c == EOF || (!isspace((unsigned char)c) && c != '#')) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto fail;
    }
    ungetc(c, fp);

    //alloc memory for image
    img = (PPMImage *)calloc(1, sizeof(PPMImage));
    if (!img) {
         fprintf(stderr, "Unable to allocate memory\n");
         goto fail;
    }

    //read image size information
    result = readHeaderNumber(fp, &img->x);
    if (result == READ_OK)
        result = readHeaderNumber(fp, &img->y);
    if (result == READ_TRUNCATED) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto fail;
    }
    if (result != READ_OK || img->x == 0 || img->y == 0 ||
        img->x > SIZE_MAX / img->y ||
        img->x * img->y > SIZE_MAX / sizeof(PPMPixel) ||
        img->x * img->y > SIZE_MAX / sizeof(TXTPixel)) {
        reportImageReadError(fp, filename, "Invalid image size in");
        goto fail;
    }

    result = readHeaderNumber(fp, &img->maxValue);
    if (result == READ_TRUNCATED) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto fail;
    }
    if (result != READ_OK || img->maxValue == 0 || img->maxValue > 65535) {
        reportImageReadError(fp, filename, "Invalid rgb component in");
        goto fail;
    }
    if (!readRasterSeparator(fp)) {
        reportImageReadError(fp, filename, "Invalid image header in");
        goto fail;
    }
    //memory allocation for pixel data
    img->data = (PPMPixel*)malloc(img->x * img->y * sizeof(PPMPixel));

    if (!img->data) {
        fprintf(stderr, "Unable to allocate memory\n");
        goto fail;
    }

    for (size_t i = 0; i < img->x * img->y; ++i) {
        uint16_t *samples[] = {
            &img->data[i].red, &img->data[i].green, &img->data[i].blue
        };
        for (size_t channel = 0; channel < 3; ++channel) {
            result = readSample(fp, img->maxValue, samples[channel]);
            if (result != READ_OK) {
                if (result == READ_INVALID)
                    reportImageReadError(fp, filename, "Invalid pixel value in");
                else
                    reportImageReadError(fp, filename, "Error loading image");
                goto fail;
            }
        }
    }

    if (fclose(fp) != 0) {
        fprintf(stderr, "Error closing input file '%s'\n", filename);
        free(img->data);
        free(img);
        return NULL;
    }
    return img;

fail:
    if (img) {
        free(img->data);
        free(img);
    }
    if (fclose(fp) != 0)
        fprintf(stderr, "Error closing input file '%s'\n", filename);
    return NULL;
}

bool writeTXT(const char* filename, TXTImage* img)
{
    FILE* fp;
    size_t offset = 0;
    bool success = true;
    //open file for output
    fp = fopen(filename, "wb");
    if (!fp) {
        fprintf(stderr, "Unable to open file '%s'\n", filename);
        return false;
    }

    for (size_t i = 0; i < img->y; ++i) {
        if (fwrite(img->data + offset, 1, img->x, fp) != img->x ||
            fputc('\n', fp) == EOF) {
            fprintf(stderr, "Error writing output file '%s'\n", filename);
            success = false;
            break;
        }
        offset += img->x;
    }

    if (fclose(fp) != 0) {
        fprintf(stderr, "Error closing output file '%s'\n", filename);
        success = false;
    }
    return success;
}

double pixelBrightness(PPMPixel ppmpix, size_t maxValue)
{
    double red = ppmpix.red;
    double green = ppmpix.green;
    double blue = ppmpix.blue;
    if (maxValue != 255) {
        red = red * 255.0 / maxValue;
        green = green * 255.0 / maxValue;
        blue = blue * 255.0 / maxValue;
    }
    return (0.299*red + 0.587*green + 0.114*blue) / 25.5;
}

uint32_t pixelLuminance(PPMPixel pixel)
{
    return 299u * (uint32_t)pixel.red + 587u * (uint32_t)pixel.green +
           114u * (uint32_t)pixel.blue;
}

TXTPixel convertPPMPixelToTXTPixel(double brightness)
{
    if (brightness < 0.0)
        brightness = 0.0;
    if (brightness > 10.0)
        brightness = 10.0;

    TXTPixel txtpix;
    txtpix.c = characters[10 - (int)brightness];
    return txtpix;
}

TXTImage* convertPPMImageToTXTImage(PPMImage* img)
{
    if (!img) {
        fprintf(stderr, "Unable to convert a null image\n");
        return NULL;
    }
    TXTImage* txt = (TXTImage*)malloc(sizeof(TXTImage));
    if (!txt) {
        fprintf(stderr, "Unable to allocate memory\n");
        return NULL;
    }
    txt->x = img->x;
    txt->y = img->y;
    txt->data = (TXTPixel*)malloc(img->x * img->y * sizeof(TXTPixel));
    if (!txt->data) {
        fprintf(stderr, "Unable to allocate memory\n");
        free(txt);
        return NULL;
    }
    size_t pixelCount = img->x * img->y;
    uint32_t minLuminance = pixelLuminance(img->data[0]);
    uint32_t maxLuminance = minLuminance;
    if (contrast) {
        for (size_t i = 1; i < pixelCount; ++i) {
            uint32_t luminance = pixelLuminance(img->data[i]);
            if (luminance < minLuminance)
                minLuminance = luminance;
            if (luminance > maxLuminance)
                maxLuminance = luminance;
        }
    }

    for (size_t i = 0; i < pixelCount; ++i) {
        double brightness;
        if (contrast && maxLuminance != minLuminance) {
            uint32_t luminance = pixelLuminance(img->data[i]);
            brightness = 10.0 * (luminance - minLuminance) /
                         (maxLuminance - minLuminance);
        } else {
            brightness = pixelBrightness(img->data[i], img->maxValue);
        }
        txt->data[i] = convertPPMPixelToTXTPixel(brightness);
    }
    return txt;
}

int main(int argc, char* argv[]){
    if (argc != 4) {
        fprintf(stderr, "Usage: %s <input_ppm_file> <output_txt_file> <0/1>\n", argv[0]);
        return 1;
    }

    const char* inputFileName = argv[1];
    const char* outputFileName = argv[2];
    if (strcmp(argv[3], "0") != 0 && strcmp(argv[3], "1") != 0) {
        fprintf(stderr, "Error: contrast_flag must be 0 or 1\n");
        return 1;
    }
    contrast = (argv[3][0] == '1');

    PPMImage* ppmImage = readPPM(inputFileName);
    if (!ppmImage)
        return 1;

    TXTImage* txtImage = convertPPMImageToTXTImage(ppmImage);
    bool success = txtImage && writeTXT(outputFileName,txtImage);

    if (txtImage) {
        free(txtImage->data);
        free(txtImage);
    }
    free(ppmImage->data);
    free(ppmImage);
    return success ? 0 : 1;
}
