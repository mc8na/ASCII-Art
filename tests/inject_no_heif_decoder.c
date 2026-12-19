#include <libheif/heif.h>

int mock_heif_have_decoder_for_format(enum heif_compression_format format)
{
    (void)format;
    return 0;
}
