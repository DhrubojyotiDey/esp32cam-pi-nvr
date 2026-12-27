j='maixpy/components/micropython/port/src/omv/img/jpeg.c'
s=open(j+'.orig',encoding='utf-8').read(); t=open('fastjpeg.inc.c',encoding='utf-8').read()
a='volatile static uint64_t _t0,_t1;'
s=s.replace(a,t+'\n'+a)
b='''bool jpeg_compress(image_t *src, image_t *dst, int quality, bool realloc)
{
    int DCY=0, DCU=0, DCV=0;'''
s=s.replace(b,b+'''
    if (quality > 100) {    // 101..200: fast 4:2:0 encoder at quality-100 (101 = q50 + timing printout)
                            // 201..300: same plus auto-levels (contrast stretch from the previous frame)
        fj_levels_on = quality > 200;
        quality -= fj_levels_on ? 200 : 100;
        if (src->bpp == 2 && realloc == false && (src->w % 16) == 0 && (src->h % 16) == 0 && (src->h / 16) <= FJ_ROWS_MAX)
            return jpeg_compress_fast420(src, dst, quality);
    }''')
open(j,'w',encoding='utf-8').write(s)
