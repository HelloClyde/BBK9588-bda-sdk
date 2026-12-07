#ifndef BDA_GRAPHICS_H
#define BDA_GRAPHICS_H

#include "bda/detail/runtime.h"
#include "bda_hardware.h"

#define BDA_GUI_COLOR_KEY_BLACK_RGB565 0x0000u
#define BDA_GUI_COLOR_KEY_MAGENTA_RGB565 0xf81fu
#define BDA_GUI_OPAQUE_BLACK_RGB565 0x0001u
#define BDA_GUI_FRAMEBUFFER_WIDTH 240u
#define BDA_GUI_FRAMEBUFFER_HEIGHT 320u
#define BDA_GUI_FRAMEBUFFER_STRIDE_BYTES 480u
#define BDA_GUI_FRAMEBUFFER_SIZE_BYTES \
    (BDA_GUI_FRAMEBUFFER_STRIDE_BYTES * BDA_GUI_FRAMEBUFFER_HEIGHT)
#define BDA_GUI_FRAMEBUFFER_SUPPORT_NONE             0u
#define BDA_GUI_FRAMEBUFFER_SUPPORT_STATIC_CANDIDATE 1u
/* The existing C200 layout contract; not a new per-firmware hardware claim. */
#define BDA_GUI_FRAMEBUFFER_SUPPORT_BASELINE_LAYOUT  2u
/* Reference image used by offline tests; not a runtime firmware allowlist. */
#define BDA_GUI_FRAMEBUFFER_9688_JZ4730_RAW_SHA256 \
    "b18ce485a6ca6a8ea9ef5e3963d5970188ff7a2aeb4a6d4e58fe43625f49e514"

typedef struct bda_gui_framebuffer {
    volatile u16 *pixels;
    u32 width;
    u32 height;
    u32 stride_bytes;
    u32 rotate_180;
    u32 flip_vertical;
    u32 support_level;
} bda_gui_framebuffer_t;

/* Validate the active JZ4730 scan, using controller registers rather than
 * private firmware globals. GUI metrics/RGB queries validate its layout.
 */
static inline int bda_gui_internal_framebuffer_4730_scan(u32 physical) {
    bda_hardware_info_t hardware;
    const volatile u32 *lcd = (const volatile u32 *)0xb3050000u;
    const volatile u32 *descriptor;
    u32 descriptor_address, source, command, next;

    bda_detect_hardware(&hardware);
    if (hardware.device_model != BDA_DEVICE_MODEL_9688 ||
        hardware.chip_model != BDA_CHIP_MODEL_JZ4730)
        return -1;
    if (physical < 0x4000u ||
        physical > 0x02000000u - BDA_GUI_FRAMEBUFFER_SIZE_BYTES ||
        !(lcd[0x30u / 4u] & 8u))
        return -1;
    descriptor_address = lcd[0x40u / 4u] & 0x1fffffffu;
    if ((descriptor_address & 15u) != 0u || descriptor_address < 0x4000u ||
        descriptor_address > 0x02000000u - 16u)
        return -1;
    descriptor = (const volatile u32 *)(0xa0000000u | descriptor_address);
    next = descriptor[0]; source = descriptor[1]; command = descriptor[3];
    if ((next & 0x1fffffffu) != descriptor_address ||
        source != physical || (command & 0x10000000u) ||
        (command & 0x00ffffffu) != BDA_GUI_FRAMEBUFFER_SIZE_BYTES / 4u)
        return -1;
    /* Reject a descriptor changed while it was being sampled. */
    if ((lcd[0x40u / 4u] & 0x1fffffffu) != descriptor_address ||
        descriptor[0] != next || descriptor[1] != source ||
        descriptor[3] != command || !(lcd[0x30u / 4u] & 8u))
        return -1;
    return 0;
}

static inline int bda_gui_internal_framebuffer_layout(void *table) {
    typedef u32 (*metric_fn_t)(u32, u32);
    typedef u32 (*rgb_fn_t)(u32, u32, u32, u32);
    metric_fn_t metric = (metric_fn_t)bda_sdk_internal_api(
        table, BDA_SDK_INTERNAL_GUI_DISPLAY_METRIC
    );
    rgb_fn_t rgb = (rgb_fn_t)bda_sdk_internal_api(
        table, BDA_SDK_INTERNAL_GUI_RGB
    );
    if (!metric || (u32)metric == 0xffffffffu ||
        !rgb || (u32)rgb == 0xffffffffu)
        return -1;
    /* The supported scan remains tightly packed 240x320 RGB565, not an
     * arbitrary 16-bit surface. Reject RGB555 and swapped channel layouts. */
    if (metric(0u, 1u) != BDA_GUI_FRAMEBUFFER_WIDTH ||
        metric(0u, 2u) != BDA_GUI_FRAMEBUFFER_HEIGHT ||
        metric(0u, 5u) != 16u || metric(0u, 6u) != 2u ||
        rgb(0u, 0u, 0u, 0u) != 0x0000u ||
        rgb(0u, 255u, 0u, 0u) != 0xf800u ||
        rgb(0u, 0u, 255u, 0u) != 0x07e0u ||
        rgb(0u, 0u, 0u, 255u) != 0x001fu ||
        rgb(0u, 255u, 255u, 255u) != 0xffffu)
        return -1;
    return 0;
}

/*
 * C200knl true-hardware behavior: GUI+0x418 treats 0 as a black color key,
 * not as "no color key". No firmware-wide disable value is verified.
 *
 * When copying with BDA_GUI_COLOR_KEY_BLACK_RGB565, encode an opaque black
 * source pixel as BDA_GUI_OPAQUE_BLACK_RGB565. The one-bit blue difference is
 * visually negligible but prevents old destination pixels from showing
 * through black text, shadows and antialiasing.
 */
static inline u16 bda_gui_rgb565_avoid_black_key(u16 color) {
    return color == BDA_GUI_COLOR_KEY_BLACK_RGB565
        ? BDA_GUI_OPAQUE_BLACK_RGB565
        : color;
}

/*
 * Acquire the firmware's active C200-compatible 240x320 RGB565 scan buffer.
 * The framebuffer address comes from the GUI API and is not fixed by the SDK.
 * This wrapper validates its KSEG alias, range, alignment and orientation. On
 * success pixels uses the corresponding uncached alias.
 *
 * Return 0 on success and -1 when the firmware layout is not recognized.
 * Direct writes are a low-latency, single-buffer path rather than a vsynced
 * page flip. Keep a firmware drawing fallback for unsupported firmware.
 */
static inline int bda_gui_framebuffer_acquire(
    bda_gui_framebuffer_t *framebuffer
) {
    typedef void *(*buffer_fn_t)(void);
    typedef u32 (*orientation_fn_t)(void);
    void *table;
    void *buffer_api;
    void *orientation_api;
    orientation_fn_t mirror_api = 0;
    u32 address;
    u32 segment;
    u32 physical;
    u32 orientation;
    u32 mirror_x = 0u;
    u32 rotate_180;
    u32 flip_vertical = 0u;
    u32 support_level;

    if (!framebuffer)
        return -1;
    framebuffer->pixels = 0;
    framebuffer->width = 0u;
    framebuffer->height = 0u;
    framebuffer->stride_bytes = 0u;
    framebuffer->rotate_180 = 0u;
    framebuffer->flip_vertical = 0u;
    framebuffer->support_level = BDA_GUI_FRAMEBUFFER_SUPPORT_NONE;

    table = bda_sdk_internal_gui();
    if (!table || (u32)table == 0xffffffffu)
        return -1;
    buffer_api = bda_sdk_internal_api(
        table, BDA_SDK_INTERNAL_GUI_SCREEN_BUFFER
    );
    orientation_api = bda_sdk_internal_api(
        table, BDA_SDK_INTERNAL_GUI_SCREEN_ORIENTATION
    );
    if (!buffer_api || (u32)buffer_api == 0xffffffffu ||
        !orientation_api || (u32)orientation_api == 0xffffffffu)
        return -1;

    address = (u32)((buffer_fn_t)buffer_api)();
    orientation = ((orientation_fn_t)orientation_api)();
    segment = address & 0xe0000000u;
    physical = address & 0x1fffffffu;
    if ((segment != 0x80000000u && segment != 0xa0000000u) ||
        physical == 0u || (physical & 3u) != 0u ||
        physical > 0x20000000u - BDA_GUI_FRAMEBUFFER_SIZE_BYTES)
        return -1;

    if (orientation == 0x140u) {
        mirror_api = (orientation_fn_t)bda_sdk_internal_api(
            table, BDA_SDK_INTERNAL_GUI_SCREEN_MIRROR
        );
        if (!mirror_api || (u32)mirror_api == 0xffffffffu)
            return -1;
        mirror_x = mirror_api();
        if (mirror_x > 1u)
            return -1;
        rotate_180 = mirror_x;
        flip_vertical = !mirror_x;
        support_level = BDA_GUI_FRAMEBUFFER_SUPPORT_STATIC_CANDIDATE;
    } else {
        if (orientation != 0x130u && orientation != 0x131u)
            return -1;
        rotate_180 = orientation == 0x130u;
        support_level = BDA_GUI_FRAMEBUFFER_SUPPORT_BASELINE_LAYOUT;
    }

    if (bda_gui_internal_framebuffer_layout(table) != 0 ||
        (mirror_api && bda_gui_internal_framebuffer_4730_scan(physical) != 0) ||
        ((buffer_fn_t)buffer_api)() != (void *)address ||
        ((orientation_fn_t)orientation_api)() != orientation ||
        (mirror_api && mirror_api() != mirror_x))
        return -1;

    framebuffer->pixels = (volatile u16 *)(0xa0000000u | physical);
    framebuffer->width = BDA_GUI_FRAMEBUFFER_WIDTH;
    framebuffer->height = BDA_GUI_FRAMEBUFFER_HEIGHT;
    framebuffer->stride_bytes = BDA_GUI_FRAMEBUFFER_STRIDE_BYTES;
    framebuffer->rotate_180 = rotate_180;
    framebuffer->flip_vertical = flip_vertical;
    framebuffer->support_level = support_level;
    return 0;
}

/*
 * Copy one tightly packed 240x320 RGB565 frame to a descriptor returned by
 * bda_gui_framebuffer_acquire(). The source must be 32-bit aligned.
 *
 * Return 0 on success and -1 for an invalid descriptor or source.
 */
static inline int bda_gui_framebuffer_present_rgb565(
    const bda_gui_framebuffer_t *framebuffer,
    const u16 *source
) {
    typedef u32 framebuffer_word_t __attribute__((__may_alias__));
    const framebuffer_word_t *source_words;
    volatile framebuffer_word_t *destination_words;
    u32 remaining = (
        BDA_GUI_FRAMEBUFFER_WIDTH * BDA_GUI_FRAMEBUFFER_HEIGHT
    ) / 2u;

    if (!framebuffer || !source || ((u32)source & 3u) != 0u ||
        !framebuffer->pixels ||
        framebuffer->width != BDA_GUI_FRAMEBUFFER_WIDTH ||
        framebuffer->height != BDA_GUI_FRAMEBUFFER_HEIGHT ||
        framebuffer->stride_bytes != BDA_GUI_FRAMEBUFFER_STRIDE_BYTES ||
        framebuffer->rotate_180 > 1u || framebuffer->flip_vertical > 1u ||
        (framebuffer->rotate_180 && framebuffer->flip_vertical))
        return -1;

    source_words = (const framebuffer_word_t *)source;
    destination_words = (volatile framebuffer_word_t *)framebuffer->pixels;
    if (framebuffer->flip_vertical) {
        u32 row;
        for (row = 0u; row < BDA_GUI_FRAMEBUFFER_HEIGHT; ++row) {
            u32 column;
            const framebuffer_word_t *line = source_words +
                (BDA_GUI_FRAMEBUFFER_HEIGHT - 1u - row) *
                (BDA_GUI_FRAMEBUFFER_WIDTH / 2u);
            for (column = 0u; column < BDA_GUI_FRAMEBUFFER_WIDTH / 2u; ++column)
                *destination_words++ = line[column];
        }
    } else if (!framebuffer->rotate_180) {
        while (remaining != 0u) {
            *destination_words++ = *source_words++;
            --remaining;
        }
    } else {
        source_words += (
            BDA_GUI_FRAMEBUFFER_WIDTH * BDA_GUI_FRAMEBUFFER_HEIGHT
        ) / 2u;
        while (remaining != 0u) {
            u32 pair = *--source_words;
            *destination_words++ = (pair << 16) | (pair >> 16);
            --remaining;
        }
    }
#if defined(__mips__)
    __asm__ volatile("sync" ::: "memory");
#endif
    return 0;
}

/* Raw RGB565 picture descriptor verified for native-size GUI+0x410 draws. */
typedef struct bda_gui_picture {
    void *pixels;
    u32 width;
    u32 height;
    u32 stride_bytes;
    u8 mode10;
    u8 bits_per_pixel11;
    u8 internal12;
    u8 internal13;
    const void *source_pixels;
    s32 selected_index;
} bda_gui_picture_t;

/*
 * Verified dynamic draw guard. Use begin -> draw -> end as one complete pair
 * on an active frame. TouchStageV22 proved that end alone is not a present API.
 */
static inline int bda_gui_draw_guard_begin(void) {
    return bda_sdk_internal_call1(
        bda_sdk_internal_gui(), BDA_SDK_INTERNAL_GUI_DRAW_GUARD, 1u
    );
}

static inline int bda_gui_draw_guard_end(void) {
    return bda_sdk_internal_call1(
        bda_sdk_internal_gui(), BDA_SDK_INTERNAL_GUI_DRAW_GUARD, 0u
    );
}

/* GUI+0x2fc is a kind-indexed firmware object-table lookup, not a heap alloc. */
static inline void *bda_gui_draw_object_create(u32 kind) {
    return (void *)bda_sdk_internal_call1(
        bda_sdk_internal_gui(), BDA_SDK_INTERNAL_GUI_DRAW_OBJECT, kind
    );
}

static inline bda_handle_t bda_gui_current_draw(bda_handle_t handle) {
    return (bda_handle_t)bda_sdk_internal_call1(
        bda_sdk_internal_gui(), BDA_SDK_INTERNAL_GUI_CURRENT_DRAW, (u32)handle
    );
}

/*
 * Release one fixed draw slot returned by bda_gui_current_draw(). Call this
 * exactly once on detach or before discarding the context handle. The target
 * firmware has only five ordinary slots and does not handle exhaustion safely.
 */
static inline void bda_gui_end_draw(bda_handle_t draw_context) {
    (void)bda_sdk_internal_call1(
        bda_sdk_internal_gui(), BDA_SDK_INTERNAL_GUI_END_DRAW, (u32)draw_context
    );
}

/*
 * Create an off-screen context compatible with an active visible draw context.
 * The returned context owns firmware resources and must be released exactly
 * once with bda_gui_compatible_context_free().
 */
static inline bda_handle_t bda_gui_compatible_context_create(
    bda_handle_t source_context
) {
    return (bda_handle_t)bda_sdk_internal_call1(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_COMPAT_CREATE,
        (u32)source_context
    );
}

static inline void bda_gui_compatible_context_free(bda_handle_t context) {
    (void)bda_sdk_internal_call1(
        bda_sdk_internal_gui(), BDA_SDK_INTERNAL_GUI_COMPAT_FREE, (u32)context
    );
}

static inline void *bda_gui_select_draw_object(
    bda_handle_t context, void *object
) {
    return (void *)bda_sdk_internal_call2(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_SELECT_DRAW,
        (u32)context,
        (u32)object
    );
}

static inline int bda_gui_rgb(
    bda_handle_t context, u32 red, u32 green, u32 blue
) {
    return bda_sdk_internal_call4(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_RGB,
        (u32)context,
        red,
        green,
        blue
    );
}

static inline int bda_gui_put_pixel(
    bda_handle_t context, s32 x, s32 y, u32 color
) {
    return bda_sdk_internal_call4(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_PUT_PIXEL,
        (u32)context,
        (u32)x,
        (u32)y,
        color
    );
}

static inline int bda_gui_put_pixel_rgb(
    bda_handle_t context,
    s32 x,
    s32 y,
    u32 red,
    u32 green,
    u32 blue
) {
    return bda_sdk_internal_call6(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_PUT_PIXEL_RGB,
        (u32)context,
        (u32)x,
        (u32)y,
        red,
        green,
        blue
    );
}

static inline void bda_gui_move_to(
    bda_handle_t context, s32 x, s32 y
) {
    (void)bda_sdk_internal_call3(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_MOVE_TO,
        (u32)context,
        (u32)x,
        (u32)y
    );
}

static inline void bda_gui_line_to(
    bda_handle_t context, s32 x, s32 y
) {
    (void)bda_sdk_internal_call3(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_LINE_TO,
        (u32)context,
        (u32)x,
        (u32)y
    );
}

static inline void bda_gui_circle(
    bda_handle_t context, s32 x, s32 y, s32 radius
) {
    (void)bda_sdk_internal_call4(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_CIRCLE,
        (u32)context,
        (u32)x,
        (u32)y,
        (u32)radius
    );
}

static inline void bda_gui_rectangle(
    bda_handle_t context, s32 left, s32 top, s32 right, s32 bottom
) {
    (void)bda_sdk_internal_call5(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_RECTANGLE,
        (u32)context,
        (u32)left,
        (u32)top,
        (u32)right,
        (u32)bottom
    );
}

/*
 * Draw one complete RGB565 VX resource block at its native dimensions.
 * Width and height are read from the VX header; this API does not scale.
 *
 * This call alone does not select a color key. The black-key pitfall occurs
 * when a context containing the VX result is later submitted through
 * bda_gui_context_copy(..., BDA_GUI_COLOR_KEY_BLACK_RGB565).
 */
static inline int bda_gui_draw_vx(
    bda_handle_t context, s32 x, s32 y, const void *vx_resource
) {
    return bda_sdk_internal_call6(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_DRAW_VX,
        (u32)context,
        (u32)x,
        (u32)y,
        0u,
        0u,
        (u32)vx_resource
    );
}

/*
 * Submit a zero-initialized raw RGB565 descriptor at its native dimensions.
 * Set width, height, source_pixels and selected_index=-1. The verified path
 * requires destination width/height to equal the descriptor dimensions.
 */
static inline int bda_gui_render_picture(
    bda_handle_t context,
    s32 x,
    s32 y,
    s32 width,
    s32 height,
    const bda_gui_picture_t *picture
) {
    return bda_sdk_internal_call6(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_RENDER_PICTURE,
        (u32)context,
        (u32)x,
        (u32)y,
        (u32)width,
        (u32)height,
        (u32)picture
    );
}

/*
 * Copy a source rectangle to a visible or compatible destination context.
 * Presenting to the visible context must be enclosed by one complete dynamic
 * draw guard.
 *
 * The final argument always selects a source color to skip on verified
 * C200knl hardware. In particular, 0 skips RGB565 black; it does not disable
 * transparency. Choose a key absent from the source, or replace source pixels
 * equal to that key before copying. There is currently no verified
 * firmware-wide "no color key" value.
 */
static inline int bda_gui_context_copy(
    bda_handle_t source_context,
    s32 source_x,
    s32 source_y,
    s32 width,
    s32 height,
    bda_handle_t destination_context,
    s32 destination_x,
    s32 destination_y,
    u32 color_key_rgb565
) {
    typedef int (*fn_t)(u32, u32, u32, u32, u32, u32, u32, u32, u32);
    fn_t fn = (fn_t)bda_sdk_internal_api(
        bda_sdk_internal_gui(), BDA_SDK_INTERNAL_GUI_CONTEXT_COPY
    );
    return fn(
        (u32)source_context,
        (u32)source_x,
        (u32)source_y,
        (u32)width,
        (u32)height,
        (u32)destination_context,
        (u32)destination_x,
        (u32)destination_y,
        color_key_rgb565
    );
}

static inline int bda_gui_set_text_mode(
    bda_handle_t context, u32 mode
) {
    return bda_sdk_internal_call2(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_SET_TEXT_MODE,
        (u32)context,
        mode
    );
}

static inline int bda_gui_set_text_color(
    bda_handle_t context, u32 color
) {
    return bda_sdk_internal_call2(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_SET_TEXT_COLOR,
        (u32)context,
        color
    );
}

static inline int bda_gui_draw_text(
    bda_handle_t context, s32 x, s32 y, const char *text, s32 extra
) {
    return bda_sdk_internal_call5(
        bda_sdk_internal_gui(),
        BDA_SDK_INTERNAL_GUI_DRAW_TEXT,
        (u32)context,
        (u32)x,
        (u32)y,
        (u32)text,
        (u32)extra
    );
}

#endif
