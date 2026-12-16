#include <lcms2.h>
#include <stdio.h>

int main(int argc, char **argv)
{
    if (argc != 2)
        return 2;
    cmsCIExyY white = {0.3127, 0.3290, 1.0};
    cmsCIExyYTRIPLE primaries = {
        {0.6800, 0.3200, 1.0}, {0.2650, 0.6900, 1.0}, {0.1500, 0.0600, 1.0}
    };
    cmsToneCurve *curve = cmsBuildGamma(NULL, 2.0);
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
