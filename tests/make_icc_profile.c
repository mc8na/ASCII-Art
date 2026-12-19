#include <lcms2.h>
#include <stdio.h>
#include <string.h>

int main(int argc, char **argv)
{
    if (argc != 2 && !(argc == 3 && strcmp(argv[2], "p3-srgb") == 0))
        return 2;
    cmsCIExyY white = {0.3127, 0.3290, 1.0};
    cmsCIExyYTRIPLE primaries = {
        {0.6800, 0.3200, 1.0}, {0.2650, 0.6900, 1.0}, {0.1500, 0.0600, 1.0}
    };
    cmsFloat64Number srgb[] = {2.4, 1.0 / 1.055, 0.055 / 1.055, 1.0 / 12.92, 0.04045};
    cmsToneCurve *curve = argc == 3 ? cmsBuildParametricToneCurve(NULL, 4, srgb) :
                                     cmsBuildGamma(NULL, 2.0);
    if (!curve)
        return 1;
    cmsToneCurve *curves[] = {curve, curve, curve};
    cmsHPROFILE profile = cmsCreateRGBProfile(&white, &primaries, curves);
    cmsFreeToneCurve(curve);
    if (!profile)
        return 1;
    int success = cmsSaveProfileToFile(profile, argv[1]);
    cmsCloseProfile(profile);
    return success ? 0 : 1;
}
