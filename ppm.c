#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <math.h>
#include <ctype.h>
#include <stdint.h>

typedef struct {
     unsigned char red,green,blue;
} PPMPixel;

typedef struct {
    unsigned char c;
} TXTPixel;

typedef struct {
     size_t x, y;
     PPMPixel* data;
} PPMImage;

typedef struct {
    size_t x, y;
    TXTPixel* data;
} TXTImage;

char characters[] = {'`','.','-',':','|','+','x','=','X','#','@'};

double maxBrightness = 0.0;
double minBrightness = 255.0;

bool contrast;

#define RGB_COMPONENT_COLOR 255

bool readDimension(FILE *fp, size_t *value)
{
    int c;
    size_t result = 0;

    do {
        c = getc(fp);
    } while (c != EOF && isspace((unsigned char)c));

    if (c == EOF || !isdigit((unsigned char)c))
        return false;

    do {
        size_t digit = (size_t)(c - '0');
        if (result > (SIZE_MAX - digit) / 10)
            return false;
        result = result * 10 + digit;
        c = getc(fp);
    } while (c != EOF && isdigit((unsigned char)c));

    if (c != EOF)
        ungetc(c, fp);
    if (result == 0)
        return false;

    *value = result;
    return true;
}

PPMImage* readPPM(const char *filename)
{
    char buff[16];
    PPMImage *img = NULL;
    FILE *fp;
    int c, rgb_comp_color;
    
    //open PPM file for reading
    fp = fopen(filename, "rb");
    if (!fp) {
        fprintf(stderr, "Unable to open file '%s'\n", filename);
        exit(1);
    }

    //read image format
    if (!fgets(buff, sizeof(buff), fp)) {
        fprintf(stderr, "Unable to read image header from '%s'\n", filename);
        goto fail;
    }

    //check the image format
    if (buff[0] != 'P' || buff[1] != '6') {
         fprintf(stderr, "Invalid image format (must be 'P6')\n");
         goto fail;
    }

    //alloc memory for image
    img = (PPMImage *)calloc(1, sizeof(PPMImage));
    if (!img) {
         fprintf(stderr, "Unable to allocate memory\n");
         goto fail;
    }

    //check for comments
    c = getc(fp);
    while (c == '#') {
        do {
            c = getc(fp);
        } while (c != '\n' && c != EOF);
        if (c == EOF) {
            fprintf(stderr, "Invalid image header in '%s'\n", filename);
            goto fail;
        }
        c = getc(fp);
    }

    if (c != EOF)
        ungetc(c, fp);
    //read image size information
    if (!readDimension(fp, &img->x) || !readDimension(fp, &img->y) ||
        img->x > SIZE_MAX / img->y ||
        img->x * img->y > SIZE_MAX / sizeof(PPMPixel) ||
        img->x * img->y > SIZE_MAX / sizeof(TXTPixel) ||
        img->x > SIZE_MAX / 3) {
        fprintf(stderr, "Invalid image size (error loading '%s')\n", filename);
        goto fail;
    }

    //read rgb component
    if (fscanf(fp, "%d", &rgb_comp_color) != 1) {
        fprintf(stderr, "Invalid rgb component (error loading '%s')\n", filename);
        goto fail;
    }

    //check rgb component depth
    if (rgb_comp_color!= RGB_COMPONENT_COLOR) {
        fprintf(stderr, "'%s' does not have 8-bits components\n", filename);
        goto fail;
    }

    do {
        c = fgetc(fp);
    } while (c != '\n' && c != EOF);
    if (c == EOF) {
        fprintf(stderr, "Invalid image header in '%s'\n", filename);
        goto fail;
    }
    //memory allocation for pixel data
    img->data = (PPMPixel*)malloc(img->x * img->y * sizeof(PPMPixel));

    if (!img->data) {
        fprintf(stderr, "Unable to allocate memory\n");
        goto fail;
    }

    //read pixel data from file
    if (fread(img->data, 3 * img->x, img->y, fp) != img->y) {
        fprintf(stderr, "Error loading image '%s'\n", filename);
        goto fail;
    }

    fclose(fp);
    return img;

fail:
    if (img) {
        free(img->data);
        free(img);
    }
    fclose(fp);
    return NULL;
}

bool writeTXT(const char* filename, TXTImage* img)
{
    FILE* fp;
    size_t offset = 0;
    //open file for output
    fp = fopen(filename, "wb");
    if (!fp) {
        fprintf(stderr, "Unable to open file '%s'\n", filename);
        return false;
    }

    for (size_t i = 0; i < img->y; ++i) {
        fwrite(img->data+(offset), 1, img->x, fp);
        fprintf(fp, "\n");
        offset += img->x;
    }

    fclose(fp);
    return true;
}

TXTPixel convertPPMPixelToTXTPixel(PPMPixel ppmpix)
{
    double brightness = 0.299*ppmpix.red + 0.587*ppmpix.green + 0.114*ppmpix.blue;
    brightness /= 25.5;

    int idx;
    if (contrast)
        idx = (int) brightness;
    else
        idx = 10-(int)brightness;

    TXTPixel txtpix;
    txtpix.c = characters[idx];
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
    for (size_t i = 0; i < img->x * img->y; ++i) {
        txt->data[i] = convertPPMPixelToTXTPixel(img->data[i]);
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
    int contrastFlag = atoi(argv[3]);

    if (contrastFlag != 0 && contrastFlag != 1) {
        fprintf(stderr, "Error: contrast_flag must be 0 or 1\n");
        return 1;
    } else
        contrast = (contrastFlag == 1);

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
