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

static int write_still(const char *path)
{
    const unsigned char pixels[] = {
        0, 0, 0, 255,
        128, 128, 128, 255,
        255, 255, 255, 255,
        0, 0, 0, 0
    };
    unsigned char *encoded = NULL;
    size_t size = WebPEncodeLosslessRGBA(pixels, 4, 1, 16, &encoded);
    if (!size)
        return 1;
    int status = save_data(path, encoded, size);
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
    if (argc != 2 && argc != 3)
        return 2;
    if (argc == 3 && strcmp(argv[2], "animated") == 0)
        return write_animation(argv[1]);
    if (argc != 2)
        return 2;
    return write_still(argv[1]);
}
