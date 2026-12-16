#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <webp/encode.h>
#include <webp/mux.h>

static int save_data(const char *path, const unsigned char *data, size_t size)
{
    FILE *fp = fopen(path, "wb");
    if (!fp) {
        return 1;
    }
    int success = fwrite(data, 1, size, fp) == size;
    if (fclose(fp) != 0)
        success = 0;
    return success ? 0 : 1;
}

static int read_file(const char *path, unsigned char **data, size_t *size)
{
    FILE *fp = fopen(path, "rb");
    if (!fp)
        return 0;
    if (fseek(fp, 0, SEEK_END) != 0) {
        fclose(fp);
        return 0;
    }
    long length = ftell(fp);
    if (length < 0 || fseek(fp, 0, SEEK_SET) != 0) {
        fclose(fp);
        return 0;
    }
    *data = malloc((size_t)length ? (size_t)length : 1);
    if (!*data) {
        fclose(fp);
        return 0;
    }
    *size = (size_t)length;
    int ok = fread(*data, 1, *size, fp) == *size;
    if (fclose(fp) != 0)
        ok = 0;
    return ok;
}

static int write_still(const char *path, unsigned int orientation, const char *icc_path,
                       int varied_colors, int physical_orientation)
{
    unsigned char pixels[] = {
        0, 0, 0, 255,
        128, 128, 128, 255,
        255, 255, 255, 255,
        0, 0, 0, 0,
        255, 0, 0, 255,
        0, 255, 0, 255,
        0, 0, 255, 255,
        255, 255, 0, 255,
        20, 40, 60, 255,
        80, 100, 120, 255,
        140, 160, 180, 255,
        200, 220, 240, 255
    };
    if (varied_colors) {
        const unsigned char colors[] = {
            70, 120, 190, 255, 190, 80, 30, 255,
            128, 32, 220, 255, 0, 0, 0, 0
        };
        memcpy(pixels, colors, sizeof(colors));
    }
    int source_width = 4;
    int source_height = orientation || physical_orientation ? 3 : 1;
    int width = source_width, height = source_height;
    unsigned char transformed[sizeof(pixels)];
    if (physical_orientation) {
        width = orientation >= 5 ? source_height : source_width;
        height = orientation >= 5 ? source_width : source_height;
        for (int y = 0; y < source_height; ++y) {
            for (int x = 0; x < source_width; ++x) {
                int output_x = x, output_y = y;
                switch (orientation) {
                case 2: output_x = source_width - 1 - x; break;
                case 3:
                    output_x = source_width - 1 - x;
                    output_y = source_height - 1 - y;
                    break;
                case 4: output_y = source_height - 1 - y; break;
                case 5: output_x = y; output_y = x; break;
                case 6: output_x = source_height - 1 - y; output_y = x; break;
                case 7:
                    output_x = source_height - 1 - y;
                    output_y = source_width - 1 - x;
                    break;
                case 8: output_x = y; output_y = source_width - 1 - x; break;
                default: break;
                }
                memcpy(transformed + ((size_t)output_y * (size_t)width +
                                      (size_t)output_x) * 4,
                       pixels + ((size_t)y * (size_t)source_width + (size_t)x) * 4, 4);
            }
        }
    }
    unsigned char *encoded = NULL;
    size_t size = WebPEncodeLosslessRGBA(physical_orientation ? transformed : pixels,
                                          width, height, width * 4, &encoded);
    if (!size)
        return 1;
    if (!orientation && !icc_path && !physical_orientation) {
        int status = save_data(path, encoded, size);
        WebPFree(encoded);
        return status;
    }
    WebPMux *mux = WebPMuxNew();
    WebPData image = { encoded, size };
    WebPData output;
    WebPDataInit(&output);
    unsigned char exif[] = {
        'I', 'I', 42, 0, 8, 0, 0, 0, 1, 0,
        0x12, 1, 3, 0, 1, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0
    };
    unsigned char *icc = NULL;
    size_t icc_size = 0;
    int status = 1;
    if (!mux || WebPMuxSetImage(mux, &image, 1) != WEBP_MUX_OK)
        goto cleanup;
    if (orientation) {
        exif[18] = (unsigned char)orientation;
        WebPData metadata = { exif, sizeof(exif) };
        if (WebPMuxSetChunk(mux, "EXIF", &metadata, 1) != WEBP_MUX_OK)
            goto cleanup;
    }
    if (icc_path) {
        if (!read_file(icc_path, &icc, &icc_size))
            goto cleanup;
        WebPData profile = { icc, icc_size };
        if (WebPMuxSetChunk(mux, "ICCP", &profile, 1) != WEBP_MUX_OK)
            goto cleanup;
    }
    if (WebPMuxAssemble(mux, &output) == WEBP_MUX_OK)
        status = save_data(path, output.bytes, output.size);

cleanup:
    free(icc);
    WebPDataClear(&output);
    if (mux)
        WebPMuxDelete(mux);
    WebPFree(encoded);
    return status;
}

static int write_animation(const char *path)
{
    const unsigned char frames[][16] = {
        { 0, 0, 0, 255, 0, 0, 0, 255, 0, 0, 0, 255, 0, 0, 0, 255 },
        { 255, 255, 255, 255, 255, 255, 255, 255,
          255, 255, 255, 255, 255, 255, 255, 255 }
    };
    WebPMux *mux = WebPMuxNew();
    WebPData output;
    WebPDataInit(&output);
    int success = 0;
    if (!mux)
        return 1;
    WebPMuxAnimParams params = { 0, 0 };
    if (WebPMuxSetAnimationParams(mux, &params) != WEBP_MUX_OK ||
        WebPMuxSetCanvasSize(mux, 2, 2) != WEBP_MUX_OK)
        goto cleanup;
    for (size_t i = 0; i < 2; ++i) {
        unsigned char *encoded = NULL;
        size_t size = WebPEncodeLosslessRGBA(frames[i], 2, 2, 8, &encoded);
        if (!size)
            goto cleanup;
        WebPMuxFrameInfo frame = { 0 };
        frame.bitstream.bytes = encoded;
        frame.bitstream.size = size;
        frame.duration = 100;
        frame.id = WEBP_CHUNK_ANMF;
        frame.dispose_method = WEBP_MUX_DISPOSE_NONE;
        frame.blend_method = WEBP_MUX_NO_BLEND;
        WebPMuxError result = WebPMuxPushFrame(mux, &frame, 1);
        WebPFree(encoded);
        if (result != WEBP_MUX_OK)
            goto cleanup;
    }
    if (WebPMuxAssemble(mux, &output) != WEBP_MUX_OK)
        goto cleanup;
    success = save_data(path, output.bytes, output.size) == 0;

cleanup:
    WebPDataClear(&output);
    WebPMuxDelete(mux);
    return success ? 0 : 1;
}

int main(int argc, char **argv)
{
    if (argc != 2 && argc != 3 && argc != 4)
        return 2;
    if (argc == 3 && strcmp(argv[2], "animated") == 0)
        return write_animation(argv[1]);
    if (argc == 4 && strcmp(argv[2], "orientation") == 0) {
        char *end;
        long orientation = strtol(argv[3], &end, 10);
        if (*end || orientation < 1 || orientation > 8)
            return 2;
        return write_still(argv[1], (unsigned int)orientation, NULL, 0, 0);
    }
    if (argc == 4 && strcmp(argv[2], "orient-pixels") == 0) {
        char *end;
        long orientation = strtol(argv[3], &end, 10);
        if (*end || orientation < 1 || orientation > 8)
            return 2;
        return write_still(argv[1], (unsigned int)orientation, NULL, 0, 1);
    }
    if (argc == 4 && strcmp(argv[2], "icc") == 0)
        return write_still(argv[1], 0, argv[3], 1, 0);
    if (argc == 3 && strcmp(argv[2], "color") == 0)
        return write_still(argv[1], 0, NULL, 1, 0);
    if (argc == 2)
        return write_still(argv[1], 0, NULL, 0, 0);
    return 2;
}
