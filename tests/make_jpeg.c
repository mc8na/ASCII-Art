#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <jpeglib.h>

int main(int argc, char **argv)
{
    if (argc != 6)
        return 1;
    FILE *fp = fopen(argv[1], "wb");
    if (!fp)
        return 1;
    int width = atoi(argv[3]), height = atoi(argv[4]);
    int gray = strcmp(argv[2], "gray") == 0 || strcmp(argv[2], "gray-pattern") == 0;
    int pattern = strcmp(argv[2], "gray-pattern") == 0;
    int cmyk = strcmp(argv[2], "cmyk") == 0;
    int gradient = strcmp(argv[2], "gradient") == 0;
    int components = gray ? 1 : cmyk ? 4 : 3;
    unsigned char *row = malloc((size_t)width * (size_t)components);
    if (!row) {
        fclose(fp);
        return 1;
    }
    struct jpeg_compress_struct jpeg;
    struct jpeg_error_mgr error;
    jpeg.err = jpeg_std_error(&error);
    jpeg_create_compress(&jpeg);
    jpeg_stdio_dest(&jpeg, fp);
    jpeg.image_width = (JDIMENSION)width;
    jpeg.image_height = (JDIMENSION)height;
    jpeg.input_components = components;
    jpeg.in_color_space = gray ? JCS_GRAYSCALE : cmyk ? JCS_CMYK : JCS_RGB;
    jpeg_set_defaults(&jpeg);
    for (int c = 0; c < jpeg.num_components; ++c) {
        jpeg.comp_info[c].h_samp_factor = 1;
        jpeg.comp_info[c].v_samp_factor = 1;
    }
    jpeg_set_quality(&jpeg, 100, TRUE);
    if (strcmp(argv[5], "progressive") == 0)
        jpeg_simple_progression(&jpeg);
    jpeg_start_compress(&jpeg, TRUE);
    while (jpeg.next_scanline < jpeg.image_height) {
        for (int x = 0; x < width; ++x) {
            unsigned char value = pattern ?
                (unsigned char)(((unsigned int)x * 31 + (unsigned int)jpeg.next_scanline * 43) % 256) :
                gradient && width > 1 ?
                (unsigned char)((unsigned int)x * 255 / (unsigned int)(width - 1)) :
                x < width / 2 ? 0 : 255;
            if (cmyk) {
                row[x * 4] = value;
                row[x * 4 + 1] = value;
                row[x * 4 + 2] = value;
                row[x * 4 + 3] = 255;
            } else if (gray) {
                for (int c = 0; c < components; ++c)
                    row[x * components + c] = value;
            } else {
                row[x * 3] = 255 - value;
                row[x * 3 + 1] = value;
                row[x * 3 + 2] = 0;
            }
        }
        JSAMPROW rows[] = { row };
        jpeg_write_scanlines(&jpeg, rows, 1);
    }
    jpeg_finish_compress(&jpeg);
    jpeg_destroy_compress(&jpeg);
    free(row);
    return fclose(fp) != 0;
}
