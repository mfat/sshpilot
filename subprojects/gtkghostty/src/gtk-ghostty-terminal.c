/* SPDX-License-Identifier: LGPL-2.1-or-later
 * Copyright 2026 mFat <newmfat@gmail.com> and the gtkghostty contributors
 */
/* GtkGhosttyTerminal: a GTK4 terminal view over libghostty-vt 1.0.
 *
 * Terminal behaviour (parsing, screens, encoders, paste, formatter, effects)
 * is libghostty-vt's; this file is GTK glue. The drawing scheme -- one Pango
 * layout per run of same-styled cells, rebuilt only for dirty rows, glyphs
 * held to the cell grid by letter spacing, wide cells scaled to two cells,
 * box drawing on the grid -- follows tilix2 (https://github.com/markuman/tilix2,
 * WTFPL v2), moved from Cairo to GtkSnapshot.
 */

#include "gtk-ghostty-terminal.h"
#include "gtk-ghostty-accessible.h"
#include "gtk-ghostty-tables.h"

#include <ghostty/vt.h>
#ifdef GDK_WINDOWING_MACOS
#include <gdk/macos/gdkmacos.h>
#endif
#include <stdint.h>
#include <errno.h>
#include <string.h>

#ifdef G_OS_WIN32
# define DEFAULT_FONT "Cascadia Mono, Consolas, Courier New 11"
/* Pango on Windows falls back only along its built-in alias lists: "Monospace"
 * has no Korean font, and a named family (Consolas) has no fallback at all,
 * so Hangul, CJK and emoji showed as hex boxes. Every font gets these
 * standard Windows families appended, in order. */
# define FALLBACK_FAMILIES "Malgun Gothic,Microsoft YaHei,Yu Gothic,Segoe UI Emoji,Segoe UI Symbol"
#else
# define DEFAULT_FONT "Monospace 11"
#endif
#define DEFAULT_COLUMNS 80
#define DEFAULT_ROWS 24
#define ACCESSIBLE_DELAY_MS 30
#define DEFAULT_SCROLLBACK_LINES 10000

typedef struct
{
  int x, n;
  GdkRGBA color;
} Span;

typedef struct
{
  int x, n;
  GdkRGBA fg;
  PangoLayout *layout;
  float scale;            /* wide runs: horizontal scale to exactly two cells */
  guint underline : 1;
  guint strike : 1;
  guint overline : 1;
  guint hyperlink : 1;    /* OSC 8: dashed underline */
} Run;

typedef struct
{
  int x;
  gunichar c;
  GdkRGBA fg;
} BoxCell;

typedef struct
{
  GArray *bgs;            /* Span */
  GArray *runs;           /* Run */
  GArray *boxes;          /* BoxCell */
  GPtrArray *chars;       /* char * per column, for the block cursor */
} Row;

struct _GtkGhosttyTerminal
{
  GtkWidget parent_instance;

  GhosttyTerminal terminal;
  GhosttyRenderState render_state;
  GhosttyRenderStateRowIterator rows;
  GhosttyRenderStateImageIterator images;   /* Kitty graphics on screen */
  GArray *placements;          /* ImagePlacement, gathered each frame */
  GHashTable *textures;        /* image ID -> CachedImage */
  guint animation_id;          /* the next frame of an animated image */
  GhosttyRenderStateRowCells cells;
  GhosttyKeyEncoder key_encoder;

  GtkIMContext *im;
  GMenuModel *context_menu_model;
  guint padding_x, padding_y;    /* around the grid, in the background color */
  guint natural_columns, natural_rows;   /* the size asked for: set_grid_size() */
  int sized_cell_width, sized_cell_height;   /* the cell size libghostty-vt last got */
  gboolean scroll_on_keystroke;  /* typing goes back to the bottom (default) */
  gboolean scroll_on_output;     /* new output goes back to the bottom */
  gboolean copy_on_select;       /* selecting copies to the clipboard too */
  gboolean right_click_paste;    /* a secondary click pastes; with Shift, the menu */
  GtkGhosttyEraseBinding backspace_binding, delete_binding;
  GtkWidget *context_menu;      /* GtkPopoverMenu, a child of ours */

  PangoFontDescription *font;
  PangoFontDescription *fonts[2][2];  /* [bold][italic] */
  PangoAttrList *grid_attrs;
  int cell_width, cell_height, ascent;
  gboolean metrics_valid;

  guint columns, n_rows;
  GPtrArray *row_cache;   /* Row *, per viewport row */

  GByteArray *pending_reply;
  gboolean pending_bell, pending_title, pending_pwd, pending_progress, pending_pointer_reset;
  GtkGhosttyProgressState progress_state;   /* OSC 9;4 */
  int progress;                   /* 0 to 100, -1 if the program gave none */
  GhosttyMouseShape pointer_shape;   /* OSC 22 */
  GhosttyMods pointer_mods;          /* held: they can change what dragging does */
  GArray *pending_events;         /* PendingEvent: prompts, commands, notifications */
  char *current_directory_uri;    /* OSC 7 / 9 / 1337 CurrentDir, raw */
  guint blink_source;             /* cursor blink timer, 0 when not blinking */
  gboolean blink_off;             /* the blinking cursor is in its hidden phase */
  gint64 blink_since;             /* last input or output, for GTK's blink timeout */
  char *title;

  gboolean legacy_keyboard;
  gboolean allow_clipboard_write;
  guint wheel_lines;              /* rows per wheel notch */
  double touchpad_speed;          /* rows per row's height of finger travel */
  GtkGhosttyOptionAsAlt option_as_alt;
  gboolean alt_right;             /* the Alt/Option held is the right one */
  char *encoding;                 /* NULL: UTF-8 */
  GIConv decoder, encoder;        /* encoding -> UTF-8, UTF-8 -> encoding */
  GByteArray *undecoded;          /* an incomplete character from the last feed */
  gboolean pull_history_on_grow;
  gboolean focused;

  /* Input-method composition (preedit), drawn at the cursor. */
  char *preedit;
  PangoAttrList *preedit_attrs;
  int preedit_cursor;           /* in characters */
  GdkRectangle im_location;     /* last caret rectangle told to the IM */

  double font_scale;
  GhosttyColorRgb builtin_fg, builtin_bg;  /* what the renderer falls back to */
  GtkGhosttyCursorShape cursor_shape;
  gboolean cursor_blink;
  gboolean cursor_reset_pending;  /* waiting for the parser to reach ground */
  GString *key_commit;          /* IM text committed while filtering a key */
  GArray *held_keys;            /* keycodes pressed and not yet released */
  GhosttySearch plain_search;   /* libghostty search for plain, caseless text */
  GtkGhosttyAccessible *accessible;   /* the text screen readers get */
  guint accessible_id;
  gboolean accessible_filled;
  GRegex *search;               /* regex or case-sensitive search, if any */
  int search_row, search_column;  /* last hit (screen row), or -1 */
  /* The link under the pointer, underlined: a screen row, so it stays with
   * its text when the view scrolls. -1 when there is none. */
  gint64 hover_row;
  guint hover_start, hover_end;   /* columns, end exclusive; the end in the last row */
  guint hover_rows;               /* how many it goes on for, wrapped */
  gboolean gesture_selection;     /* the selection is the mouse's, so Shift+click extends it */
  gboolean own_word;              /* the application chose what a double click selected: */
  GhosttyPointCoordinate word_start, word_end;   /* on the screen, history included */
  gboolean wheel_reported;        /* where the remainders of scrolling were meant for */
  gboolean dark;                  /* what programs were last told of the background */

  /* GtkScrollable: the vertical adjustment mirrors libghostty's scrollbar. */
  GtkAdjustment *hadjustment, *vadjustment;
  GtkScrollablePolicy hscroll_policy, vscroll_policy;
  gboolean syncing_adjustment;

  /* Pointer: mouse reports and libghostty's selection gesture. */
  GhosttyMouseEncoder mouse_encoder;
  GhosttyMouseEvent mouse_event;
  GhosttySelectionGesture gesture;
  GhosttySelectionGestureEvent gesture_press, gesture_drag, gesture_release, gesture_tick;
  gboolean selecting;
  char *selected_before;        /* the selected text before output came, to see it change */
  guint selection_check_id;
  gint64 selection_check_cost;  /* microseconds the last look took */
  GByteArray *held_output;      /* fed while selecting, shown after; NULL when not holding */
  guint buttons_down;           /* bit per GDK button reported to the program */
  double pointer_x, pointer_y;
  double scroll_remainder, scroll_remainder_x;
  guint report_column, report_row;   /* the cell last reported to the program */
  guint autoscroll_id;
};

enum
{
  PROP_0,
  PROP_COLUMNS,
  PROP_ROWS,
  PROP_TITLE,
  PROP_PROGRESS_STATE,
  PROP_PROGRESS,
  PROP_POINTER_SHAPE,
  PROP_LEGACY_KEYBOARD,
  PROP_PULL_HISTORY_ON_GROW,
  PROP_FONT_DESC,
  PROP_ALLOW_CLIPBOARD_WRITE,
  PROP_CURRENT_DIRECTORY_URI,
  PROP_ENCODING,
  PROP_WHEEL_SCROLL_LINES,
  PROP_TOUCHPAD_SCROLL_SPEED,
  PROP_OPTION_AS_ALT,
  PROP_CONTEXT_MENU_MODEL,
  PROP_PADDING_X,
  PROP_PADDING_Y,
  PROP_SCROLL_ON_KEYSTROKE,
  PROP_SCROLL_ON_OUTPUT,
  PROP_COPY_ON_SELECT,
  PROP_RIGHT_CLICK_PASTE,
  PROP_BACKSPACE_BINDING,
  PROP_DELETE_BINDING,
  N_PROPS,
  /* GtkScrollable, overridden */
  PROP_HADJUSTMENT = N_PROPS,
  PROP_VADJUSTMENT,
  PROP_HSCROLL_POLICY,
  PROP_VSCROLL_POLICY,
};

enum
{
  SIGNAL_INPUT,
  SIGNAL_REPLY,
  SIGNAL_SELECT_WORD,
  SIGNAL_SIZE_CHANGED,
  SIGNAL_BELL,
  SIGNAL_CONTENTS_CHANGED,
  SIGNAL_SELECTION_CHANGED,
  SIGNAL_SHELL_PROMPT,
  SIGNAL_COMMAND_STARTED,
  SIGNAL_COMMAND_FINISHED,
  SIGNAL_NOTIFICATION,
  SIGNAL_SETUP_CONTEXT_MENU,
  SIGNAL_UNSAFE_PASTE,
  N_SIGNALS
};

static GParamSpec *properties[N_PROPS];

static GByteArray *decode_output (GtkGhosttyTerminal *self, const guint8 *data, gsize length);
static GByteArray *encode_input (GtkGhosttyTerminal *self, const guint8 *data, gsize length);
static guint signals[N_SIGNALS];

G_DEFINE_ENUM_TYPE (GtkGhosttyOptionAsAlt, gtk_ghostty_option_as_alt,
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_OPTION_AS_ALT_NEVER, "never"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_OPTION_AS_ALT_ALWAYS, "always"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_OPTION_AS_ALT_LEFT, "left"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_OPTION_AS_ALT_RIGHT, "right"))

G_DEFINE_ENUM_TYPE (GtkGhosttyEraseBinding, gtk_ghostty_erase_binding,
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_ERASE_AUTO, "auto"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_ERASE_ASCII_BACKSPACE, "ascii-backspace"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_ERASE_ASCII_DELETE, "ascii-delete"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_ERASE_DELETE_SEQUENCE, "delete-sequence"))

G_DEFINE_ENUM_TYPE (GtkGhosttyCursorShape, gtk_ghostty_cursor_shape,
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_CURSOR_SHAPE_BLOCK, "block"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_CURSOR_SHAPE_IBEAM, "ibeam"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_CURSOR_SHAPE_UNDERLINE, "underline"))

G_DEFINE_ENUM_TYPE (GtkGhosttyProgressState, gtk_ghostty_progress_state,
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_PROGRESS_STATE_NONE, "none"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_PROGRESS_STATE_NORMAL, "normal"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_PROGRESS_STATE_ERROR, "error"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_PROGRESS_STATE_INDETERMINATE, "indeterminate"),
  G_DEFINE_ENUM_VALUE (GTK_GHOSTTY_PROGRESS_STATE_PAUSED, "paused"))

static void accessible_text_init (GtkAccessibleTextInterface *iface);

/**
 * GtkGhosttyTerminal:
 *
 * A terminal: it shows the output it is given and reports what the user types.
 *
 * It does not run anything itself. Give it output with
 * [method@GtkGhostty.Terminal.feed], and send the data of
 * [signal@GtkGhostty.Terminal::input] and [signal@GtkGhostty.Terminal::reply]
 * to the program, whatever connects the two. For a program on this computer,
 * [class@GtkGhostty.Pty] does all that.
 *
 * It is a [iface@Gtk.Scrollable]: put it in a [class@Gtk.ScrolledWindow] for a
 * scroll bar.
 */
G_DEFINE_FINAL_TYPE_WITH_CODE (GtkGhosttyTerminal, gtk_ghostty_terminal, GTK_TYPE_WIDGET,
                               G_IMPLEMENT_INTERFACE (GTK_TYPE_SCROLLABLE, NULL)
                               G_IMPLEMENT_INTERFACE (GTK_TYPE_ACCESSIBLE_TEXT, accessible_text_init))

static void update_adjustment (GtkGhosttyTerminal *self);
static void to_grid (GtkGhosttyTerminal *self, double *x, double *y);
static void viewport_cell (GtkGhosttyTerminal *self, double x, double y, guint *column, guint *row);
static char *format_range (GtkGhosttyTerminal *self, const GhosttySelection *selection,
                           GhosttyFormatterFormat emit, bool unwrap);
static void scroll_to_bottom (GtkGhosttyTerminal *self);
static gboolean is_grid_symbol (gunichar c);
static void apply_pending_cursor_reset (GtkGhosttyTerminal *self);

/* ------------------------------------------------------------------ rows */

static void
row_free (gpointer data)
{
  Row *row = data;
  for (guint i = 0; i < row->runs->len; i++)
    g_clear_object (&g_array_index (row->runs, Run, i).layout);
  g_array_unref (row->bgs);
  g_array_unref (row->runs);
  g_array_unref (row->boxes);
  g_ptr_array_unref (row->chars);
  g_free (row);
}

static Row *
row_new (void)
{
  Row *row = g_new0 (Row, 1);
  row->bgs = g_array_new (FALSE, FALSE, sizeof (Span));
  row->runs = g_array_new (FALSE, FALSE, sizeof (Run));
  row->boxes = g_array_new (FALSE, FALSE, sizeof (BoxCell));
  row->chars = g_ptr_array_new_with_free_func (g_free);
  return row;
}

static GdkRGBA
rgba (GhosttyColorRgb c)
{
  return (GdkRGBA) { c.r / 255.f, c.g / 255.f, c.b / 255.f, 1.f };
}

static gboolean
rgba_equal (const GdkRGBA *a, const GdkRGBA *b)
{
  return a->red == b->red && a->green == b->green && a->blue == b->blue && a->alpha == b->alpha;
}

/* ------------------------------------------------------------- effects */

static void
on_write_pty (GhosttyTerminal terminal, void *userdata, const uint8_t *data, size_t len)
{
  GtkGhosttyTerminal *self = userdata;
  /* Never re-enter the terminal from a callback: queue, emit after the write. */
  g_byte_array_append (self->pending_reply, data, (guint) len);
}

/* Shell integration (OSC 133) and notification (OSC 9, OSC 777) events,
 * queued from the callbacks and emitted after the write, like the others. */
typedef enum {
  EVENT_PROMPT,
  EVENT_COMMAND_STARTED,
  EVENT_COMMAND_FINISHED,
  EVENT_NOTIFICATION,
} PendingEventKind;

typedef struct {
  PendingEventKind kind;
  gboolean has_exit_code;
  int exit_code;
  char *text;     /* the command line, or the notification's title */
  char *body;     /* the notification's body */
} PendingEvent;

static void
pending_event_clear (gpointer data)
{
  PendingEvent *event = data;
  g_free (event->text);
  g_free (event->body);
}

static char *
copy_string (GhosttyString string)
{
  return string.ptr != NULL && string.len > 0 ? g_utf8_make_valid ((const char *) string.ptr, string.len) : NULL;
}

static void
on_semantic_prompt (GhosttyTerminal terminal, void *userdata, const GhosttyTerminalSemanticPrompt *prompt)
{
  GtkGhosttyTerminal *self = userdata;
  PendingEvent event = { 0 };

  switch (prompt->kind)
    {
    case GHOSTTY_SEMANTIC_PROMPT_PROMPT_START:
      if (prompt->prompt_kind != GHOSTTY_SEMANTIC_PROMPT_PROMPT_PRIMARY)
        return;
      event.kind = EVENT_PROMPT;
      break;
    case GHOSTTY_SEMANTIC_PROMPT_OUTPUT_START:
      event.kind = EVENT_COMMAND_STARTED;
      event.text = copy_string (prompt->command);
      break;
    case GHOSTTY_SEMANTIC_PROMPT_COMMAND_END:
      event.kind = EVENT_COMMAND_FINISHED;
      event.has_exit_code = prompt->has_exit_code;
      event.exit_code = prompt->exit_code;
      break;
    default:
      return;
    }
  g_array_append_val (self->pending_events, event);
}

static void
on_desktop_notification (GhosttyTerminal terminal, void *userdata,
                         const GhosttyTerminalDesktopNotification *notification)
{
  GtkGhosttyTerminal *self = userdata;
  PendingEvent event = { EVENT_NOTIFICATION };

  event.text = copy_string (notification->title);
  event.body = copy_string (notification->body);
  g_array_append_val (self->pending_events, event);
}

/* OSC 9;4. Also called with "remove" when the terminal is reset. */
static void
on_progress_report (GhosttyTerminal terminal, void *userdata, const GhosttyTerminalProgressReport *report)
{
  GtkGhosttyTerminal *self = userdata;

  switch (report->state)
    {
    case GHOSTTY_TERMINAL_PROGRESS_STATE_SET: self->progress_state = GTK_GHOSTTY_PROGRESS_STATE_NORMAL; break;
    case GHOSTTY_TERMINAL_PROGRESS_STATE_ERROR: self->progress_state = GTK_GHOSTTY_PROGRESS_STATE_ERROR; break;
    case GHOSTTY_TERMINAL_PROGRESS_STATE_INDETERMINATE:
      self->progress_state = GTK_GHOSTTY_PROGRESS_STATE_INDETERMINATE;
      break;
    case GHOSTTY_TERMINAL_PROGRESS_STATE_PAUSE: self->progress_state = GTK_GHOSTTY_PROGRESS_STATE_PAUSED; break;
    default: self->progress_state = GTK_GHOSTTY_PROGRESS_STATE_NONE; break;
    }
  if (self->progress_state == GTK_GHOSTTY_PROGRESS_STATE_NONE)
    self->progress = -1;
  else if (report->progress >= 0 || self->progress_state != GTK_GHOSTTY_PROGRESS_STATE_PAUSED)
    self->progress = CLAMP (report->progress, -1, 100);   /* a pause need not say where */
  self->pending_progress = TRUE;
}

/* A program's full reset (RIS) leaves the pointer it chose, which Ghostty
 * takes back with the rest. */
static void
on_program_reset (GhosttyTerminal terminal, void *userdata)
{
  GTK_GHOSTTY_TERMINAL (userdata)->pending_pointer_reset = TRUE;
}

static const guint8 text_pointer[] = "\x1b]22;text\x1b\\";

/* The CSS names of GhosttyMouseShape's values, in their order. */
static const char * const pointer_shapes[] = {
  "default", "context-menu", "help", "pointer", "progress", "wait", "cell", "crosshair", "text",
  "vertical-text", "alias", "copy", "move", "no-drop", "not-allowed", "grab", "grabbing", "all-scroll",
  "col-resize", "row-resize", "n-resize", "e-resize", "s-resize", "w-resize", "ne-resize", "nw-resize",
  "se-resize", "sw-resize", "ew-resize", "ns-resize", "nesw-resize", "nwse-resize", "zoom-in", "zoom-out",
};

static const char *
pointer_shape_name (GhosttyMouseShape shape)
{
  return (gsize) shape < G_N_ELEMENTS (pointer_shapes) ? pointer_shapes[shape] : "text";
}

/* The program's pointer, or what dragging would do with the modifiers held:
 * a cross for a rectangle, the text pointer where Shift selects. */
static void
update_pointer (GtkGhosttyTerminal *self)
{
  bool tracking = false;
  gboolean shift = (self->pointer_mods & GHOSTTY_MODS_SHIFT) != 0, rectangle;

  if (self->hover_row >= 0)
    return;   /* on a link the pointer is the host's */
#ifdef __APPLE__
  rectangle = (self->pointer_mods & GHOSTTY_MODS_ALT) != 0;
#else
  rectangle = (self->pointer_mods & (GHOSTTY_MODS_CTRL | GHOSTTY_MODS_SUPER)) != 0
              && (self->pointer_mods & GHOSTTY_MODS_ALT) != 0;
#endif
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_MOUSE_TRACKING, &tracking);
  gtk_widget_set_cursor_from_name (GTK_WIDGET (self),
                                   rectangle && (shift || !tracking) ? "crosshair"
                                   : shift ? "text" : pointer_shape_name (self->pointer_shape));
}

static void
on_bell (GhosttyTerminal terminal, void *userdata)
{
  GTK_GHOSTTY_TERMINAL (userdata)->pending_bell = TRUE;
}

static void
on_title_changed (GhosttyTerminal terminal, void *userdata)
{
  GTK_GHOSTTY_TERMINAL (userdata)->pending_title = TRUE;
}

static void
on_pwd_changed (GhosttyTerminal terminal, void *userdata)
{
  GTK_GHOSTTY_TERMINAL (userdata)->pending_pwd = TRUE;
}

static bool
on_device_attributes (GhosttyTerminal terminal, void *userdata, GhosttyDeviceAttributes *out)
{
  return false;  /* the library's default attributes */
}

/* XTWINOPS size reports (CSI 14/16/18 t) and mode 2048: image tools size
 * their pictures from the cell size. */
static bool
on_size (GhosttyTerminal terminal, void *userdata, GhosttySizeReportSize *out)
{
  GtkGhosttyTerminal *self = userdata;
  out->rows = (uint16_t) self->n_rows;
  out->columns = (uint16_t) self->columns;
  out->cell_width = (uint32_t) MAX (1, self->cell_width);
  out->cell_height = (uint32_t) MAX (1, self->cell_height);
  return true;
}

/* XTVERSION (CSI > q). */
static GhosttyString
on_xtversion (GhosttyTerminal terminal, void *userdata)
{
  static const char version[] = "gtkghostty " GTK_GHOSTTY_VERSION;
  return (GhosttyString) { (const uint8_t *) version, sizeof version - 1 };
}

/* Colour scheme query (CSI ? 996 n): what the program draws on is the
 * terminal's background, so its brightness decides. */
/* OSC 52 (and OSC 1337 Copy, kitty OSC 5522) writes: a program sets the
 * clipboard, as tmux and editors do to copy across SSH. Plain text only.
 * Reads are not registered, so programs cannot read the clipboard: they
 * would have to be answered before this returns, and GTK reads the system
 * clipboard asynchronously; they would also let a remote host read what
 * the user copied locally. */
static void
on_clipboard_write (GhosttyTerminal terminal, void *userdata, const GhosttyClipboardWrite *write)
{
  GtkGhosttyTerminal *self = userdata;
  GhosttyClipboardWriteReply reply = GHOSTTY_INIT_SIZED (GhosttyClipboardWriteReply);
  GdkClipboard *clipboard;
  const GhosttyClipboardContent *text = NULL;
  (void) terminal;

  reply.result = GHOSTTY_CLIPBOARD_WRITE_RESULT_DENIED;
  if (!self->allow_clipboard_write)
    goto done;
  clipboard = write->location == GHOSTTY_CLIPBOARD_LOCATION_STANDARD
                ? gtk_widget_get_clipboard (GTK_WIDGET (self))
                : gtk_widget_get_primary_clipboard (GTK_WIDGET (self));
  if (write->contents_len == 0)
    {
      gdk_clipboard_set_content (clipboard, NULL);
      reply.result = GHOSTTY_CLIPBOARD_WRITE_RESULT_SUCCESS;
      goto done;
    }
  for (size_t i = 0; i < write->contents_len && text == NULL; i++)
    {
      const GhosttyString *mime = &write->contents[i].mime;
      if (mime->len >= 10 && memcmp (mime->ptr, "text/plain", 10) == 0)
        text = &write->contents[i];
    }
  reply.result = GHOSTTY_CLIPBOARD_WRITE_RESULT_UNSUPPORTED;
  if (text == NULL)
    goto done;
  reply.result = GHOSTTY_CLIPBOARD_WRITE_RESULT_INVALID_DATA;
  if (g_utf8_validate_len ((const char *) text->data.ptr, text->data.len, NULL))
    {
      char *value = g_strndup ((const char *) text->data.ptr, text->data.len);
      gdk_clipboard_set_text (clipboard, value);
      g_free (value);
      reply.result = GHOSTTY_CLIPBOARD_WRITE_RESULT_SUCCESS;
    }
done:
  write->reply (write, &reply);
}

static bool
on_color_scheme (GhosttyTerminal terminal, void *userdata, GhosttyColorScheme *out)
{
  GhosttyColorRgb background = { 0, 0, 0 };  /* libghostty's default background */
  ghostty_terminal_get (terminal, GHOSTTY_TERMINAL_DATA_COLOR_BACKGROUND, &background);
  *out = ghostty_color_perceived_luminance (&background) < 0.5 ? GHOSTTY_COLOR_SCHEME_DARK
                                                               : GHOSTTY_COLOR_SCHEME_LIGHT;
  return true;
}

static void
flush_effects (GtkGhosttyTerminal *self)
{
  if (self->pending_reply->len > 0)
    {
      GBytes *reply = self->encoder != (GIConv) -1
        ? g_byte_array_free_to_bytes (encode_input (self, self->pending_reply->data, self->pending_reply->len))
        : g_bytes_new (self->pending_reply->data, self->pending_reply->len);
      g_byte_array_set_size (self->pending_reply, 0);
      g_signal_emit (self, signals[SIGNAL_REPLY], 0, reply);
      g_bytes_unref (reply);
    }
  if (self->pending_title)
    {
      GhosttyString title = { 0 };
      self->pending_title = FALSE;
      g_free (self->title);
      self->title = NULL;
      if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_TITLE, &title) == GHOSTTY_SUCCESS
          && title.ptr != NULL)
        self->title = g_utf8_make_valid ((const char *) title.ptr, title.len);
      g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_TITLE]);
    }
  if (self->pending_pwd)
    {
      GhosttyString pwd = { 0 };
      self->pending_pwd = FALSE;
      g_clear_pointer (&self->current_directory_uri, g_free);
      if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_PWD, &pwd) == GHOSTTY_SUCCESS
          && pwd.ptr != NULL && pwd.len > 0)
        self->current_directory_uri = g_utf8_make_valid ((const char *) pwd.ptr, pwd.len);
      g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_CURRENT_DIRECTORY_URI]);
    }
  if (self->pending_bell)
    {
      self->pending_bell = FALSE;
      g_signal_emit (self, signals[SIGNAL_BELL], 0);
    }
  if (self->pending_progress)
    {
      self->pending_progress = FALSE;
      g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_PROGRESS_STATE]);
      g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_PROGRESS]);
    }
  /* The pointer a program asks for (OSC 22) has no callback: looked up. */
  if (self->pending_pointer_reset)
    {
      self->pending_pointer_reset = FALSE;
      ghostty_terminal_vt_write (self->terminal, text_pointer, sizeof text_pointer - 1);
    }
  {
    GhosttyMouseShape shape = GHOSTTY_MOUSE_SHAPE_TEXT;
    if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_MOUSE_SHAPE, &shape) == GHOSTTY_SUCCESS
        && shape != self->pointer_shape)
      {
        self->pointer_shape = shape;
        update_pointer (self);
        g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_POINTER_SHAPE]);
      }
  }
  if (self->pending_events->len > 0)
    {
      /* Taken first: a handler may feed the terminal again. */
      GArray *events = self->pending_events;
      self->pending_events = g_array_new (FALSE, FALSE, sizeof (PendingEvent));
      g_array_set_clear_func (self->pending_events, pending_event_clear);
      for (guint i = 0; i < events->len; i++)
        {
          PendingEvent *event = &g_array_index (events, PendingEvent, i);
          switch (event->kind)
            {
            case EVENT_PROMPT:
              g_signal_emit (self, signals[SIGNAL_SHELL_PROMPT], 0);
              break;
            case EVENT_COMMAND_STARTED:
              g_signal_emit (self, signals[SIGNAL_COMMAND_STARTED], 0, event->text);
              break;
            case EVENT_COMMAND_FINISHED:
              g_signal_emit (self, signals[SIGNAL_COMMAND_FINISHED], 0, event->has_exit_code, event->exit_code);
              break;
            case EVENT_NOTIFICATION:
              g_signal_emit (self, signals[SIGNAL_NOTIFICATION], 0, event->text, event->body);
              break;
            }
        }
      g_array_unref (events);
    }
}

static void
emit_input (GtkGhosttyTerminal *self, const guint8 *data, gsize len)
{
  GBytes *bytes;
  if (len == 0)
    return;
  if (self->encoder != (GIConv) -1)
    bytes = g_byte_array_free_to_bytes (encode_input (self, data, len));
  else
    bytes = g_bytes_new (data, len);
  g_signal_emit (self, signals[SIGNAL_INPUT], 0, bytes);
  g_bytes_unref (bytes);
}

/* ------------------------------------------------------------- metrics */

static void
ensure_metrics (GtkGhosttyTerminal *self)
{
  PangoContext *context;
  PangoLayout *probe;
  PangoRectangle logical;
  int baseline;

  if (self->metrics_valid)
    return;

  for (int bold = 0; bold < 2; bold++)
    for (int italic = 0; italic < 2; italic++)
      {
        PangoFontDescription *desc = pango_font_description_copy (self->font);
        if (self->font_scale != 1.0)
          {
            int size = pango_font_description_get_size (desc);
            int scaled = MAX (PANGO_SCALE, (int) (size * self->font_scale + 0.5));
            if (pango_font_description_get_size_is_absolute (desc))
              pango_font_description_set_absolute_size (desc, scaled);
            else
              pango_font_description_set_size (desc, scaled);
          }
#ifdef FALLBACK_FAMILIES
        const char *family = pango_font_description_get_family (desc);
        if (family != NULL)
          {
            char *families = g_strconcat (family, ",", FALLBACK_FAMILIES, NULL);
            pango_font_description_set_family (desc, families);
            g_free (families);
          }
#endif
        if (bold)
          pango_font_description_set_weight (desc, PANGO_WEIGHT_BOLD);
        if (italic)
          pango_font_description_set_style (desc, PANGO_STYLE_ITALIC);
        g_clear_pointer (&self->fonts[bold][italic], pango_font_description_free);
        self->fonts[bold][italic] = desc;
      }

  context = gtk_widget_get_pango_context (GTK_WIDGET (self));
  probe = pango_layout_new (context);
  pango_layout_set_font_description (probe, self->fonts[0][0]);
  pango_layout_set_text (probe, "M", -1);
  pango_layout_get_extents (probe, NULL, &logical);
  baseline = pango_layout_get_baseline (probe);
  g_object_unref (probe);

  self->cell_width = MAX (1, PANGO_PIXELS_CEIL (logical.width));
  self->cell_height = MAX (1, PANGO_PIXELS_CEIL (logical.height));
  self->ascent = PANGO_PIXELS (baseline);

  /* Stretch every glyph's advance to the cell (tilix2): long runs then stay
   * on the grid instead of drifting by the font's sub-pixel advance. */
  g_clear_pointer (&self->grid_attrs, pango_attr_list_unref);
  self->grid_attrs = pango_attr_list_new ();
  pango_attr_list_insert (self->grid_attrs,
                          pango_attr_letter_spacing_new (self->cell_width * PANGO_SCALE - logical.width));

  g_ptr_array_set_size (self->row_cache, 0);
  self->metrics_valid = TRUE;
}

/* ------------------------------------------------------------ geometry */

static void
apply_grid_size (GtkGhosttyTerminal *self, guint columns, guint n_rows)
{
  columns = CLAMP (columns, 1, G_MAXUINT16);
  n_rows = CLAMP (n_rows, 1, G_MAXUINT16);
  /* The same grid with another font is a resize too: libghostty-vt sizes
   * images and answers pixel size queries from the cell size. */
  if (columns == self->columns && n_rows == self->n_rows
      && self->cell_width == self->sized_cell_width && self->cell_height == self->sized_cell_height)
    return;
  self->columns = columns;
  self->n_rows = n_rows;
  self->sized_cell_width = self->cell_width;
  self->sized_cell_height = self->cell_height;
  ghostty_terminal_resize (self->terminal, columns, n_rows,
                           MAX (1, self->cell_width), MAX (1, self->cell_height));
  self->hover_row = -1;  /* reflow moved the text it was on */
  self->own_word = FALSE;
  g_ptr_array_set_size (self->row_cache, 0);
  flush_effects (self);
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_COLUMNS]);
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_ROWS]);
  g_signal_emit (self, signals[SIGNAL_SIZE_CHANGED], 0,
                 columns, n_rows, (guint) self->cell_width, (guint) self->cell_height);
  update_adjustment (self);
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

static void
gtk_ghostty_terminal_measure (GtkWidget *widget, GtkOrientation orientation, int for_size,
                              int *minimum, int *natural, int *minimum_baseline, int *natural_baseline)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  ensure_metrics (self);
  if (orientation == GTK_ORIENTATION_HORIZONTAL)
    {
      *minimum = self->cell_width + 2 * (int) self->padding_x;
      *natural = self->cell_width * (int) self->natural_columns + 2 * (int) self->padding_x;
    }
  else
    {
      *minimum = self->cell_height + 2 * (int) self->padding_y;
      *natural = self->cell_height * (int) self->natural_rows + 2 * (int) self->padding_y;
    }
}

static void
gtk_ghostty_terminal_size_allocate (GtkWidget *widget, int width, int height, int baseline)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  ensure_metrics (self);
  apply_grid_size (self, MAX (1, (width - 2 * (int) self->padding_x) / self->cell_width),
                   MAX (1, (height - 2 * (int) self->padding_y) / self->cell_height));
  if (self->context_menu != NULL)
    gtk_popover_present (GTK_POPOVER (self->context_menu));
}

/* ------------------------------------------------------------- drawing */

static void
add_bg (Row *row, int x, const GdkRGBA *color)
{
  if (row->bgs->len > 0)
    {
      Span *last = &g_array_index (row->bgs, Span, row->bgs->len - 1);
      if (last->x + last->n == x && rgba_equal (&last->color, color))
        {
          last->n++;
          return;
        }
    }
  g_array_append_val (row->bgs, ((Span) { x, 1, *color }));
}

typedef struct
{
  int x, n;
  GdkRGBA fg;
  gboolean bold, italic, wide, underline, strike, overline, hyperlink;
  GString *text;
} PendingRun;

static void
close_run (GtkGhosttyTerminal *self, Row *row, PendingRun *run)
{
  Run out = { 0 };
  PangoLayout *layout;
  if (run->text == NULL)
    return;
  layout = pango_layout_new (gtk_widget_get_pango_context (GTK_WIDGET (self)));
  pango_layout_set_font_description (layout, self->fonts[run->bold][run->italic]);
  pango_layout_set_text (layout, run->text->str, (int) run->text->len);
  if (!run->wide)
    pango_layout_set_attributes (layout, self->grid_attrs);
  out.x = run->x;
  out.n = run->n;
  out.fg = run->fg;
  out.layout = layout;
  out.underline = run->underline;
  out.strike = run->strike;
  out.overline = run->overline;
  out.hyperlink = run->hyperlink;
  if (run->wide)
    {
      int width = 0;
      pango_layout_get_pixel_size (layout, &width, NULL);
      out.scale = (float) (2 * self->cell_width) / MAX (1, width);
    }
  g_array_append_val (row->runs, out);
  g_string_free (run->text, TRUE);
  run->text = NULL;
}

/* The current iterator row -> backgrounds, text runs and grid-drawn cells. */
static Row *
build_row (GtkGhosttyTerminal *self, const GdkRGBA *fg_default, const GdkRGBA *bg_default)
{
  Row *row = row_new ();
  GhosttyRenderStateRowSelection selection = GHOSTTY_INIT_SIZED (GhosttyRenderStateRowSelection);
  int sel_start = -1, sel_end = -1;
  uint8_t text_buf[256];
  PendingRun run = { 0 };
  int x = 0;

  ghostty_render_state_row_get (self->rows, GHOSTTY_RENDER_STATE_ROW_DATA_CELLS, &self->cells);
  if (ghostty_render_state_row_get (self->rows, GHOSTTY_RENDER_STATE_ROW_DATA_SELECTION, &selection)
      == GHOSTTY_SUCCESS)
    {
      sel_start = selection.start_x;
      sel_end = selection.end_x;
    }

  while (ghostty_render_state_row_cells_next (self->cells))
    {
      GhosttyBuffer text = { text_buf, sizeof text_buf, 0 };
      GhosttyColorRgb color;
      GdkRGBA fg = *fg_default, bg;
      gboolean has_bg = FALSE, bold = FALSE, italic = FALSE;
      gboolean underline = FALSE, strike = FALSE, overline = FALSE, invisible = FALSE;
      bool styled = false;
      const char *str = "";
      gsize len = 0;
      char *owned = NULL;

      if (ghostty_render_state_row_cells_get (self->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_GRAPHEMES_UTF8,
                                              &text) == GHOSTTY_SUCCESS)
        {
          str = (const char *) text_buf;
          len = text.len;
        }
      else
        {
          str = "\xEF\xBF\xBD";  /* cluster over 256 bytes: replacement character */
          len = 3;
        }

      if (ghostty_render_state_row_cells_get (self->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_BG_COLOR,
                                              &color) == GHOSTTY_SUCCESS)
        {
          bg = rgba (color);
          has_bg = TRUE;
        }
      ghostty_render_state_row_cells_get (self->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_HAS_STYLING, &styled);
      if (styled)
        {
          GhosttyStyle style;
          ghostty_render_state_row_cells_get (self->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_STYLE, &style);
          if (ghostty_render_state_row_cells_get (self->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_FG_COLOR,
                                                  &color) == GHOSTTY_SUCCESS)
            fg = rgba (color);
          bold = (style.flags & GHOSTTY_STYLE_FLAG_BOLD) != 0;
          italic = (style.flags & GHOSTTY_STYLE_FLAG_ITALIC) != 0;
          underline = GHOSTTY_STYLE_UNDERLINE (style) != GHOSTTY_SGR_UNDERLINE_NONE;
          strike = (style.flags & GHOSTTY_STYLE_FLAG_STRIKETHROUGH) != 0;
          overline = (style.flags & GHOSTTY_STYLE_FLAG_OVERLINE) != 0;
          invisible = (style.flags & GHOSTTY_STYLE_FLAG_INVISIBLE) != 0;
          if (style.flags & GHOSTTY_STYLE_FLAG_INVERSE)
            {
              GdkRGBA old_bg = has_bg ? bg : *bg_default;
              bg = fg;
              has_bg = TRUE;
              fg = old_bg;
            }
          if (style.flags & GHOSTTY_STYLE_FLAG_FAINT)
            {
              fg.red *= 0.6f;
              fg.green *= 0.6f;
              fg.blue *= 0.6f;
            }
        }
      if (x >= sel_start && x <= sel_end)
        {
          GdkRGBA old_bg = has_bg ? bg : *bg_default;
          bg = fg;
          has_bg = TRUE;
          fg = old_bg;
        }
      if (invisible)
        len = 0;
      if (has_bg && !rgba_equal (&bg, bg_default))
        add_bg (row, x, &bg);

      owned = g_strndup (str, len);
      g_ptr_array_add (row->chars, owned);

      if (len == 0)
        close_run (self, row, &run);
      else
        {
          gunichar c = g_utf8_get_char_validated (owned, len);
          if (g_utf8_strlen (owned, len) == 1 && is_grid_symbol (c))
            {
              close_run (self, row, &run);
              g_array_append_val (row->boxes, ((BoxCell) { x, c, fg }));
            }
          else
            {
              GhosttyCell raw = 0;
              GhosttyCellWide wide = GHOSTTY_CELL_WIDE_NARROW;
              bool linked = false;
              gboolean is_wide, hyperlink;
              ghostty_render_state_row_cells_get (self->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_RAW, &raw);
              ghostty_cell_get (raw, GHOSTTY_CELL_DATA_WIDE, &wide);
              ghostty_cell_get (raw, GHOSTTY_CELL_DATA_HAS_HYPERLINK, &linked);
              is_wide = wide == GHOSTTY_CELL_WIDE_WIDE;
              hyperlink = linked;
              /* Wide cells (CJK, emoji) get a run of their own, never merged. */
              if (run.text != NULL && !is_wide && !run.wide && run.x + run.n == x
                  && rgba_equal (&run.fg, &fg) && run.bold == bold && run.italic == italic
                  && run.underline == underline && run.strike == strike && run.overline == overline
                  && run.hyperlink == hyperlink)
                {
                  g_string_append_len (run.text, owned, len);
                  run.n++;
                }
              else
                {
                  close_run (self, row, &run);
                  run = (PendingRun) { x, is_wide ? 2 : 1, fg, bold, italic, is_wide,
                                       underline, strike, overline, hyperlink, g_string_new_len (owned, len) };
                }
            }
        }
      x++;
    }
  close_run (self, row, &run);
  return row;
}

static void
append_rect (GtkSnapshot *snapshot, const GdkRGBA *color, double x, double y, double w, double h)
{
  if (w <= 0 || h <= 0)
    return;
  gtk_snapshot_append_color (snapshot, color, &GRAPHENE_RECT_INIT ((float) x, (float) y, (float) w, (float) h));
}

/* A dashed one-pixel line, dashes aligned to the grid so neighbours join. */
static void
append_dashes (GtkSnapshot *snapshot, const GdkRGBA *color, float x, float y, float w)
{
  const float dash = 3, gap = 2;
  float start = (float) (((int) x / 5) * 5);  /* x >= 0; one dash + gap */
  for (float at = start; at < x + w; at += dash + gap)
    {
      float from = MAX (at, x), to = MIN (at + dash, x + w);
      append_rect (snapshot, color, from, y, to - from, 1);
    }
}

static void
draw_box (GtkSnapshot *snapshot, const GtkGhosttyBoxGlyph *glyph, const GdkRGBA *color,
          int x, int y, int w, int h)
{
  if (glyph->kind == GTK_GHOSTTY_BOX_SHADE)
    {
      GdkRGBA shaded = *color;
      shaded.alpha *= glyph->shade;
      append_rect (snapshot, &shaded, x, y, w, h);
    }
  else if (glyph->kind == GTK_GHOSTTY_BOX_RECTS)
    {
      for (int i = 0; i < glyph->n_rects; i++)
        {
          const float *r = glyph->rects[i];
          int x1 = x + (int) (r[0] * (float) w + 0.5f), y1 = y + (int) (r[1] * (float) h + 0.5f);
          int x2 = x + (int) ((r[0] + r[2]) * (float) w + 0.5f), y2 = y + (int) ((r[1] + r[3]) * (float) h + 0.5f);
          append_rect (snapshot, color, x1, y1, x2 - x1, y2 - y1);
        }
    }
  else
    {
      int light = MAX (1, h / 16);
      int cx = x + w / 2, cy = y + h / 2;  /* lines run through these pixels */
      if (glyph->arc)
        {
          /* ╭╮╯╰: a quarter curve from the vertical edge to the horizontal one. */
          float px = (float) cx + (float) (light % 2) / 2.f, py = (float) cy + (float) (light % 2) / 2.f;
          GskPathBuilder *builder = gsk_path_builder_new ();
          GskStroke *stroke = gsk_stroke_new ((float) light);
          GskPath *path;
          gsk_path_builder_move_to (builder, px, (float) (glyph->arms[3] ? y + h : y));
          gsk_path_builder_cubic_to (builder, px, py, px, py, (float) (glyph->arms[1] ? x + w : x), py);
          path = gsk_path_builder_free_to_path (builder);
          gtk_snapshot_append_stroke (snapshot, path, stroke, color);
          gsk_path_unref (path);
          gsk_stroke_free (stroke);
          return;
        }
      for (int arm = 0; arm < 4; arm++)
        {
          int weight = glyph->arms[arm], t, a;
          if (weight == 0)
            continue;
          t = weight == 1 ? light : 2 * light + 1;
          a = t / 2;
          switch (arm)
            {
            case 0: append_rect (snapshot, color, x, cy - a, cx - x + t - a, t); break;
            case 1: append_rect (snapshot, color, cx - a, cy - a, x + w - cx + a, t); break;
            case 2: append_rect (snapshot, color, cx - a, y, t, cy - y + t - a); break;
            default: append_rect (snapshot, color, cx - a, cy - a, t, y + h - cy + a); break;
            }
        }
    }
}

/* ----------------------------------------------------- grid symbols */

/* Characters drawn on the cell grid instead of by the font, so neighbours
 * join without gaps whatever font is installed: box drawing and block
 * elements (the generated tables), Powerline separators, braille and
 * sextants. */

static gboolean
is_braille (gunichar c)
{
  return c >= 0x2800 && c <= 0x28FF;
}

static gboolean
is_sextant (gunichar c)
{
  return c >= 0x1FB00 && c <= 0x1FB3B;
}

static gboolean
is_powerline (gunichar c)
{
  return c >= 0xE0B0 && c <= 0xE0BF;
}

static gboolean
is_grid_symbol (gunichar c)
{
  return gtk_ghostty_box_glyph (c) != NULL || is_braille (c) || is_sextant (c) || is_powerline (c);
}

static void
fill_path (GtkSnapshot *snapshot, GskPathBuilder *builder, const GdkRGBA *color)
{
  GskPath *path = gsk_path_builder_free_to_path (builder);
  gtk_snapshot_append_fill (snapshot, path, GSK_FILL_RULE_WINDING, color);
  gsk_path_unref (path);
}

static void
stroke_path (GtkSnapshot *snapshot, GskPathBuilder *builder, const GdkRGBA *color, float width)
{
  GskPath *path = gsk_path_builder_free_to_path (builder);
  GskStroke *stroke = gsk_stroke_new (width);
  gtk_snapshot_append_stroke (snapshot, path, stroke, color);
  gsk_stroke_free (stroke);
  gsk_path_unref (path);
}

/* Braille: dots 1-3 and 7 down the left column, 4-6 and 8 down the right. */
static void
draw_braille (GtkSnapshot *snapshot, gunichar c, const GdkRGBA *color, int x, int y, int w, int h)
{
  static const int column[8] = { 0, 0, 0, 1, 1, 1, 0, 1 };
  static const int row[8] = { 0, 1, 2, 0, 1, 2, 3, 3 };
  guint bits = c - 0x2800;
  float dot = MAX (1.f, MIN (w / 4.f, h / 8.f));
  for (int i = 0; i < 8; i++)
    if (bits & (1u << i))
      {
        float cx = x + w * (column[i] ? 0.72f : 0.28f);
        float cy = y + h * (0.125f + row[i] * 0.25f);
        GskPathBuilder *builder = gsk_path_builder_new ();
        gsk_path_builder_add_circle (builder, &GRAPHENE_POINT_INIT (cx, cy), dot / 2 + 0.25f);
        fill_path (snapshot, builder, color);
      }
}

/* Sextants: 2x3 blocks. U+1FB00.. enumerate the patterns 1..62 without the
 * two that are the left and right half blocks (21 and 42). */
static void
draw_sextant (GtkSnapshot *snapshot, gunichar c, const GdkRGBA *color, int x, int y, int w, int h)
{
  guint pattern = c - 0x1FB00 + 1;
  if (pattern >= 21)
    pattern++;
  if (pattern >= 42)
    pattern++;
  for (int i = 0; i < 6; i++)
    if (pattern & (1u << i))
      {
        int col = i % 2, rw = i / 2;
        int x1 = x + (col ? w / 2 : 0), x2 = x + (col ? w : w / 2);
        int y1 = y + (rw * h + 1) / 3, y2 = y + ((rw + 1) * h + 1) / 3;
        append_rect (snapshot, color, x1, y1, x2 - x1, y2 - y1);
      }
}

/* Powerline separators: solid and thin triangles, half circles and slants. */
static void
draw_powerline (GtkSnapshot *snapshot, gunichar c, const GdkRGBA *color, int x, int y, int w, int h)
{
  GskPathBuilder *b = gsk_path_builder_new ();
  float l = (float) x, r = (float) (x + w), t = (float) y, bo = (float) (y + h), m = y + h / 2.f;
  float thin = MAX (1.f, h / 16.f);
  gboolean solid = (c - 0xE0B0) % 2 == 0;
  switch (c)
    {
    case 0xE0B0: case 0xE0B1:  /* right-pointing triangle */
      gsk_path_builder_move_to (b, l, t);
      gsk_path_builder_line_to (b, r, m);
      gsk_path_builder_line_to (b, l, bo);
      break;
    case 0xE0B2: case 0xE0B3:  /* left-pointing triangle */
      gsk_path_builder_move_to (b, r, t);
      gsk_path_builder_line_to (b, l, m);
      gsk_path_builder_line_to (b, r, bo);
      break;
    case 0xE0B4: case 0xE0B5:  /* right half circle */
      gsk_path_builder_move_to (b, l, t);
      gsk_path_builder_cubic_to (b, r, t, r, bo, l, bo);
      break;
    case 0xE0B6: case 0xE0B7:  /* left half circle */
      gsk_path_builder_move_to (b, r, t);
      gsk_path_builder_cubic_to (b, l, t, l, bo, r, bo);
      break;
    case 0xE0B8: case 0xE0B9:  /* lower-left triangle / backslash */
      gsk_path_builder_move_to (b, l, t);
      gsk_path_builder_line_to (b, r, bo);
      if (solid)
        gsk_path_builder_line_to (b, l, bo);
      break;
    case 0xE0BA: case 0xE0BB:  /* lower-right triangle / slash */
      gsk_path_builder_move_to (b, r, t);
      gsk_path_builder_line_to (b, l, bo);
      if (solid)
        gsk_path_builder_line_to (b, r, bo);
      break;
    case 0xE0BC: case 0xE0BD:  /* upper-left triangle / slash */
      gsk_path_builder_move_to (b, l, bo);
      gsk_path_builder_line_to (b, r, t);
      if (solid)
        gsk_path_builder_line_to (b, l, t);
      break;
    default:  /* 0xE0BE, 0xE0BF: upper-right triangle / backslash */
      gsk_path_builder_move_to (b, l, t);
      gsk_path_builder_line_to (b, r, bo);
      if (solid)
        gsk_path_builder_line_to (b, r, t);
      break;
    }
  if (solid)
    {
      gsk_path_builder_close (b);
      fill_path (snapshot, b, color);
    }
  else
    stroke_path (snapshot, b, color, thin);
}

static void
draw_symbol (GtkSnapshot *snapshot, gunichar c, const GdkRGBA *color, int x, int y, int w, int h)
{
  const GtkGhosttyBoxGlyph *glyph = gtk_ghostty_box_glyph (c);
  if (glyph != NULL)
    draw_box (snapshot, glyph, color, x, y, w, h);
  else if (is_braille (c))
    draw_braille (snapshot, c, color, x, y, w, h);
  else if (is_sextant (c))
    draw_sextant (snapshot, c, color, x, y, w, h);
  else if (is_powerline (c))
    draw_powerline (snapshot, c, color, x, y, w, h);
}

static void
draw_layout (GtkSnapshot *snapshot, PangoLayout *layout, const GdkRGBA *color, double x, double y, float scale)
{
  gtk_snapshot_save (snapshot);
  gtk_snapshot_translate (snapshot, &GRAPHENE_POINT_INIT ((float) x, (float) y));
  if (scale > 0)
    gtk_snapshot_scale (snapshot, scale, 1);
  gtk_snapshot_append_layout (snapshot, layout, color);
  gtk_snapshot_restore (snapshot);
}

/* ------------------------------------------------------------- preedit */

/* The composition an input method is showing, laid out as cells from the
 * terminal cursor: grapheme widths from libghostty (the same rules the
 * terminal applies when the text is committed), wrapped at the right edge,
 * shifted up when it would leave the bottom, and hidden while the cursor
 * is scrolled out of view. The layout follows Kwi's PreeditLayout design
 * (see NOTICE). */

typedef struct
{
  int x, y, width;
  int byte_start, byte_end;     /* into self->preedit */
} PreeditCell;

typedef struct
{
  GdkRGBA fg, bg;
  gboolean bold;
  PangoUnderline underline;
} PreeditStyle;

static PreeditStyle
preedit_style (GtkGhosttyTerminal *self, int start, int end, const GdkRGBA *fg, const GdkRGBA *bg)
{
  PreeditStyle style = { *fg, *bg, FALSE, PANGO_UNDERLINE_SINGLE };
  GSList *attributes;
  if (self->preedit_attrs == NULL)
    return style;
  attributes = pango_attr_list_get_attributes (self->preedit_attrs);
  for (GSList *l = attributes; l != NULL; l = l->next)
    {
      PangoAttribute *attr = l->data;
      if ((int) attr->start_index >= end || (int) attr->end_index <= start)
        continue;
      switch (attr->klass->type)
        {
        case PANGO_ATTR_UNDERLINE:
          style.underline = (PangoUnderline) ((PangoAttrInt *) attr)->value;
          break;
        case PANGO_ATTR_FOREGROUND:
          {
            PangoColor c = ((PangoAttrColor *) attr)->color;
            style.fg = (GdkRGBA) { c.red / 65535.f, c.green / 65535.f, c.blue / 65535.f, 1.f };
          }
          break;
        case PANGO_ATTR_BACKGROUND:
          {
            PangoColor c = ((PangoAttrColor *) attr)->color;
            style.bg = (GdkRGBA) { c.red / 65535.f, c.green / 65535.f, c.blue / 65535.f, 1.f };
          }
          break;
        case PANGO_ATTR_WEIGHT:
          style.bold = ((PangoAttrInt *) attr)->value >= PANGO_WEIGHT_BOLD;
          break;
        default:
          break;
        }
    }
  g_slist_free_full (attributes, (GDestroyNotify) pango_attribute_destroy);
  return style;
}

/* Lays the preedit out from cursor (x, y); returns the cells and sets the
 * caret. NULL when there is nothing to draw. */
static GArray *
layout_preedit (GtkGhosttyTerminal *self, int cursor_x, int cursor_y, int *caret_x, int *caret_y)
{
  GArray *cells;
  gunichar *cps;
  glong n = 0;
  const char *p;
  int x = cursor_x, y = cursor_y, last_row, shift, columns = (int) self->columns, rows = (int) self->n_rows;

  *caret_x = cursor_x;
  *caret_y = cursor_y;
  if (self->preedit == NULL || self->preedit[0] == '\0' || columns <= 0)
    return NULL;
  cps = g_utf8_to_ucs4_fast (self->preedit, -1, &n);
  cells = g_array_new (FALSE, FALSE, sizeof (PreeditCell));
  p = self->preedit;
  for (glong i = 0; i < n;)
    {
      uint8_t ghostty_width = 1;
      size_t count = ghostty_unicode_grapheme_width ((const uint32_t *) cps + i, (size_t) (n - i), &ghostty_width);
      PreeditCell cell;
      const char *end = p;
      if (count == 0)
        count = 1;
      for (size_t k = 0; k < count; k++)
        end = g_utf8_next_char (end);
      /* An isolated combining mark still gets a cell; one column clips wide clusters. */
      cell.width = CLAMP ((int) ghostty_width, 1, MIN (2, columns));
      if (x + cell.width > columns)
        {
          x = 0;
          y++;
        }
      /* An IM caret inside a cluster snaps to the cluster. */
      if (self->preedit_cursor >= i && self->preedit_cursor < i + (glong) count)
        {
          *caret_x = x;
          *caret_y = y;
        }
      cell.x = x;
      cell.y = y;
      cell.byte_start = (int) (p - self->preedit);
      cell.byte_end = (int) (end - self->preedit);
      g_array_append_val (cells, cell);
      x += cell.width;
      p = end;
      i += (glong) count;
    }
  if (self->preedit_cursor >= n)
    {
      *caret_x = MIN (x, columns - 1);
      *caret_y = y;
    }
  g_free (cps);

  last_row = MAX (*caret_y, cells->len > 0 ? g_array_index (cells, PreeditCell, cells->len - 1).y : 0);
  shift = MIN (*caret_y, MAX (0, last_row - rows + 1));
  *caret_y -= shift;
  for (guint i = 0; i < cells->len;)
    {
      PreeditCell *cell = &g_array_index (cells, PreeditCell, i);
      cell->y -= shift;
      if (cell->y < 0 || cell->y >= rows)
        g_array_remove_index (cells, i);
      else
        i++;
    }
  return cells;
}

static void
tell_im_location (GtkGhosttyTerminal *self, int x, int y)
{
  GdkRectangle rect = { (int) self->padding_x + x * self->cell_width, (int) self->padding_y + y * self->cell_height,
                        self->cell_width, self->cell_height };
  if (rect.x == self->im_location.x && rect.y == self->im_location.y
      && rect.width == self->im_location.width && rect.height == self->im_location.height)
    return;
  self->im_location = rect;
  gtk_im_context_set_cursor_location (self->im, &rect);
}

/* Draws the composition; FALSE when there is none (the normal cursor shows). */
static gboolean
draw_preedit (GtkGhosttyTerminal *self, GtkSnapshot *snapshot, const GdkRGBA *fg, const GdkRGBA *bg)
{
  GhosttyRenderStateCursor cursor = GHOSTTY_INIT_SIZED (GhosttyRenderStateCursor);
  GArray *cells;
  int caret_x, caret_y, cw = self->cell_width, ch = self->cell_height;
  GdkRGBA caret_color = *fg;

  if (ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_CURSOR, &cursor) != GHOSTTY_SUCCESS
      || !cursor.viewport_has_value)
    return self->preedit != NULL && self->preedit[0] != '\0';  /* no anchor while scrolled back */
  tell_im_location (self, cursor.viewport_x, cursor.viewport_y);
  cells = layout_preedit (self, cursor.viewport_x, cursor.viewport_y, &caret_x, &caret_y);
  if (cells == NULL)
    return FALSE;
  for (guint i = 0; i < cells->len; i++)
    {
      PreeditCell *cell = &g_array_index (cells, PreeditCell, i);
      PreeditStyle style = preedit_style (self, cell->byte_start, cell->byte_end, fg, bg);
      PangoLayout *layout = pango_layout_new (gtk_widget_get_pango_context (GTK_WIDGET (self)));
      double left = (double) cell->x * cw, top = (double) cell->y * ch;
      float scale = 0;
      append_rect (snapshot, &style.bg, left, top, cell->width * cw, ch);
      pango_layout_set_font_description (layout, self->fonts[style.bold][0]);
      pango_layout_set_text (layout, self->preedit + cell->byte_start, cell->byte_end - cell->byte_start);
      if (cell->width == 2)
        {
          int width = 0;
          pango_layout_get_pixel_size (layout, &width, NULL);
          scale = (float) (2 * cw) / MAX (1, width);
        }
      draw_layout (snapshot, layout, &style.fg, left, top, scale);
      g_object_unref (layout);
      if (style.underline != PANGO_UNDERLINE_NONE)
        append_rect (snapshot, &style.fg, left, top + ch - 2, cell->width * cw, 1);
      if (cell->x == caret_x && cell->y == caret_y)
        caret_color = style.fg;
    }
  g_array_unref (cells);
  append_rect (snapshot, &caret_color, (double) caret_x * cw, (double) caret_y * ch, 2, ch);
  tell_im_location (self, caret_x, caret_y);
  return TRUE;
}

static void
on_preedit_changed (GtkIMContext *im, GtkGhosttyTerminal *self)
{
  g_clear_pointer (&self->preedit, g_free);
  g_clear_pointer (&self->preedit_attrs, pango_attr_list_unref);
  gtk_im_context_get_preedit_string (im, &self->preedit, &self->preedit_attrs, &self->preedit_cursor);
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

/* ------------------------------------------------------------- blinking */

/* The cursor blinks when the terminal says so (the default set with
 * gtk_ghostty_terminal_set_cursor_blink(), a program's DECSCUSR, mode 12),
 * at GTK's gtk-cursor-blink-time, only while focused, and stops after
 * gtk-cursor-blink-timeout seconds without input or output, like GTK's text
 * widgets. Input and output show it solid again. */

static gboolean
cursor_wants_blink (GtkGhosttyTerminal *self)
{
  bool blinking = false;
  GtkSettings *settings = gtk_widget_get_settings (GTK_WIDGET (self));
  gboolean enabled = TRUE;
  if (!self->focused)
    return FALSE;
  g_object_get (settings, "gtk-cursor-blink", &enabled, NULL);
  if (!enabled)
    return FALSE;
  return ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_CURSOR_BLINKING, &blinking)
           == GHOSTTY_SUCCESS && blinking;
}

static gboolean
on_blink (gpointer data)
{
  GtkGhosttyTerminal *self = data;
  GtkSettings *settings = gtk_widget_get_settings (GTK_WIDGET (self));
  int timeout_s = 10;
  g_object_get (settings, "gtk-cursor-blink-timeout", &timeout_s, NULL);
  if (!cursor_wants_blink (self)
      || (timeout_s > 0 && g_get_monotonic_time () - self->blink_since > (gint64) timeout_s * G_USEC_PER_SEC))
    {
      self->blink_off = FALSE;
      self->blink_source = 0;
      gtk_widget_queue_draw (GTK_WIDGET (self));
      return G_SOURCE_REMOVE;
    }
  self->blink_off = !self->blink_off;
  gtk_widget_queue_draw (GTK_WIDGET (self));
  return G_SOURCE_CONTINUE;
}

/* Show the cursor solid now and (re)start blinking if it should. */
static void
restart_blink (GtkGhosttyTerminal *self)
{
  GtkSettings *settings = gtk_widget_get_settings (GTK_WIDGET (self));
  int period_ms = 1200;
  g_clear_handle_id (&self->blink_source, g_source_remove);
  self->blink_off = FALSE;
  self->blink_since = g_get_monotonic_time ();
  if (!cursor_wants_blink (self))
    return;
  g_object_get (settings, "gtk-cursor-blink-time", &period_ms, NULL);
  self->blink_source = g_timeout_add (MAX (100, period_ms / 2), on_blink, self);
}

static void
draw_cursor (GtkGhosttyTerminal *self, GtkSnapshot *snapshot, const GhosttyRenderStateColors *colors,
             const GdkRGBA *fg_default, const GdkRGBA *bg_default)
{
  GhosttyRenderStateCursor cursor = GHOSTTY_INIT_SIZED (GhosttyRenderStateCursor);
  GdkRGBA color;
  int cw = self->cell_width, ch = self->cell_height, x, y;

  if (ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_CURSOR, &cursor) != GHOSTTY_SUCCESS
      || !cursor.visible || !cursor.viewport_has_value)
    return;
  if (self->blink_off)
    return;
  /* Start blinking when the terminal turned it on (DECSCUSR, mode 12). */
  if (self->blink_source == 0 && cursor_wants_blink (self))
    restart_blink (self);
  x = cursor.viewport_x - (cursor.wide_tail ? 1 : 0);
  y = cursor.viewport_y;
  if ((guint) y >= self->row_cache->len)
    return;
  color = colors->cursor_has_value ? rgba (colors->cursor) : *fg_default;

  if (cursor.visual_style == GHOSTTY_CURSOR_STYLE_BAR)
    append_rect (snapshot, &color, x * cw, y * ch, 2, ch);
  else if (cursor.visual_style == GHOSTTY_CURSOR_STYLE_UNDERLINE)
    append_rect (snapshot, &color, x * cw, (y + 1) * ch - 2, cw, 2);
  else if (cursor.visual_style == GHOSTTY_CURSOR_STYLE_BLOCK_HOLLOW || !self->focused)
    {
      append_rect (snapshot, &color, x * cw, y * ch, cw, 1);
      append_rect (snapshot, &color, x * cw, (y + 1) * ch - 1, cw, 1);
      append_rect (snapshot, &color, x * cw, y * ch, 1, ch);
      append_rect (snapshot, &color, (x + 1) * cw - 1, y * ch, 1, ch);
    }
  else
    {
      /* Block: fill the cell, then the character on top in the background colour. */
      Row *row = g_ptr_array_index (self->row_cache, y);
      append_rect (snapshot, &color, x * cw, y * ch, cw, ch);
      if ((guint) x < row->chars->len)
        {
          const char *text = g_ptr_array_index (row->chars, x);
          gunichar symbol = text[0] ? g_utf8_get_char (text) : 0;
          if (symbol != 0 && is_grid_symbol (symbol))
            draw_symbol (snapshot, symbol, bg_default, x * cw, y * ch, cw, ch);
          else if (text[0])
            {
              PangoLayout *layout = pango_layout_new (gtk_widget_get_pango_context (GTK_WIDGET (self)));
              pango_layout_set_font_description (layout, self->fonts[0][0]);
              pango_layout_set_text (layout, text, -1);
              draw_layout (snapshot, layout, bg_default, x * cw, y * ch, 0);
              g_object_unref (layout);
            }
        }
    }
}

/* ------------------------------------------------------------- images */

/* Kitty graphics: libghostty-vt parses the protocol, keeps the images and
 * says where they are on screen (the render state's image list); here they
 * become textures and are drawn in their layers. */

typedef struct {
  guint32 image_id;
  guint64 generation;
  GhosttyImageLayer layer;
  gint32 z, column, row;
  guint32 offset_x, offset_y, width, height, source_x, source_y, source_width, source_height;
} ImagePlacement;

typedef struct {
  guint64 generation;
  GdkTexture *texture;
} CachedImage;

static void
cached_image_free (gpointer data)
{
  CachedImage *cached = data;
  g_clear_object (&cached->texture);
  g_free (cached);
}

/* libghostty-vt asks the embedder to decode PNG (the Kitty protocol's
 * f=100, which most image tools send): GTK does, and hands back RGBA in a
 * buffer from the library's allocator, which then owns it. */
static bool
decode_png (void *userdata, const GhosttyAllocator *allocator, const uint8_t *data, size_t length,
            GhosttySysImage *out)
{
  /* Freed by hand: g_autoptr needs GCC or Clang, and MSVC builds this too. */
  GBytes *bytes = g_bytes_new_static (data, length);
  GdkTexture *texture = gdk_texture_new_from_bytes (bytes, NULL);
  GdkTextureDownloader *downloader;
  gsize width, height, size;
  uint8_t *pixels = NULL;

  g_bytes_unref (bytes);
  if (texture == NULL)
    return false;
  width = (gsize) gdk_texture_get_width (texture);
  height = (gsize) gdk_texture_get_height (texture);
  size = width * height * 4;
  if (width > 0 && height > 0 && width * height <= 64u * 1024 * 1024)
    pixels = ghostty_alloc (allocator, size);
  if (pixels == NULL)
    {
      g_object_unref (texture);
      return false;
    }
  downloader = gdk_texture_downloader_new (texture);
  gdk_texture_downloader_set_format (downloader, GDK_MEMORY_R8G8B8A8);   /* straight alpha, as the library wants */
  gdk_texture_downloader_download_into (downloader, pixels, width * 4);
  gdk_texture_downloader_free (downloader);
  g_object_unref (texture);
  out->width = (uint32_t) width;
  out->height = (uint32_t) height;
  out->data = pixels;
  out->data_len = size;
  return true;
}

/* libghostty-vt's own messages, as debug messages (G_MESSAGES_DEBUG=libghostty-vt). */
static void
log_message (void *userdata, GhosttySysLogLevel level, const uint8_t *scope, size_t scope_len,
             const uint8_t *message, size_t message_len)
{
  g_log ("libghostty-vt", G_LOG_LEVEL_DEBUG, "%s%.*s%s%.*s",
         level <= GHOSTTY_SYS_LOG_LEVEL_WARNING ? "warning: " : "",
         (int) scope_len, (const char *) scope, scope_len > 0 ? ": " : "", (int) message_len, (const char *) message);
}

static GhosttyKittyGraphics
kitty_graphics (GtkGhosttyTerminal *self)
{
  GhosttyKittyGraphics graphics = NULL;
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_KITTY_GRAPHICS, &graphics);
  return graphics;
}

/* The image as a texture: made again only when its pixels changed. */
static GdkTexture *
image_texture (GtkGhosttyTerminal *self, guint32 id, guint64 generation)
{
  CachedImage *cached = g_hash_table_lookup (self->textures, GUINT_TO_POINTER (id));
  GhosttyKittyGraphics graphics;
  GhosttyKittyGraphicsImage image;
  uint32_t width = 0, height = 0;
  GhosttyKittyImageFormat format = GHOSTTY_KITTY_IMAGE_FORMAT_RGBA;
  GhosttyString pixels = { 0 };
  const GhosttyKittyGraphicsImageData keys[] = {
    GHOSTTY_KITTY_GRAPHICS_IMAGE_DATA_WIDTH, GHOSTTY_KITTY_GRAPHICS_IMAGE_DATA_HEIGHT,
    GHOSTTY_KITTY_GRAPHICS_IMAGE_DATA_FORMAT, GHOSTTY_KITTY_GRAPHICS_IMAGE_DATA_PIXELS,
  };
  void *values[] = { &width, &height, &format, &pixels };
  GBytes *bytes;
  gsize channels;
  GdkMemoryFormat memory_format;

  if (cached != NULL && cached->generation == generation)
    return cached->texture;
  graphics = kitty_graphics (self);
  image = graphics != NULL ? ghostty_kitty_graphics_image (graphics, id) : NULL;
  if (image == NULL
      || ghostty_kitty_graphics_image_get_multi (image, G_N_ELEMENTS (keys), keys, values, NULL) != GHOSTTY_SUCCESS
      || width == 0 || height == 0 || (guint64) width * height > 64u * 1024 * 1024)
    return NULL;
  channels = format == GHOSTTY_KITTY_IMAGE_FORMAT_RGB ? 3
             : format == GHOSTTY_KITTY_IMAGE_FORMAT_RGBA ? 4
             : format == GHOSTTY_KITTY_IMAGE_FORMAT_GRAY_ALPHA ? 2
             : format == GHOSTTY_KITTY_IMAGE_FORMAT_GRAY ? 1 : 0;
  if (channels == 0 || (guint64) width * height * channels != pixels.len)
    return NULL;
  if (channels >= 3)
    {
      /* The pixels are borrowed until the terminal changes: copied. */
      bytes = g_bytes_new (pixels.ptr, pixels.len);
      memory_format = channels == 4 ? GDK_MEMORY_R8G8B8A8 : GDK_MEMORY_R8G8B8;
    }
  else
    {
      /* Gray (and alpha) to RGBA. */
      guint8 *rgba = g_malloc ((gsize) width * height * 4);
      for (gsize i = 0; i < (gsize) width * height; i++)
        {
          const guint8 *source = pixels.ptr + i * channels;
          rgba[i * 4] = rgba[i * 4 + 1] = rgba[i * 4 + 2] = source[0];
          rgba[i * 4 + 3] = channels == 2 ? source[1] : 255;
        }
      bytes = g_bytes_new_take (rgba, (gsize) width * height * 4);
      channels = 4;
      memory_format = GDK_MEMORY_R8G8B8A8;
    }
  if (cached == NULL)
    {
      cached = g_new0 (CachedImage, 1);
      g_hash_table_insert (self->textures, GUINT_TO_POINTER (id), cached);
    }
  g_clear_object (&cached->texture);
  cached->texture = gdk_memory_texture_new ((int) width, (int) height, memory_format, bytes, width * channels);
  g_bytes_unref (bytes);
  cached->generation = generation;
  return cached->texture;
}

static gint
by_z (gconstpointer a, gconstpointer b)
{
  const ImagePlacement *pa = a, *pb = b;
  return pa->z < pb->z ? -1 : pa->z > pb->z;
}

/* The placements on screen, from the render state just updated; textures
 * of images no longer shown are let go. */
static void
gather_images (GtkGhosttyTerminal *self)
{
  GHashTableIter iter;
  gpointer key;

  g_array_set_size (self->placements, 0);
  /* No iterator (a libghostty-vt built without Kitty graphics): no images. */
  if (self->images != NULL
      && ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_IMAGE_ITERATOR, &self->images)
         == GHOSTTY_SUCCESS)
    while (ghostty_render_state_image_iterator_next (self->images))
      {
        ImagePlacement placement = { 0 };
        GhosttyImageLayer layer = GHOSTTY_IMAGE_LAYER_ABOVE_TEXT;
        GhosttyImageProtocol protocol = GHOSTTY_IMAGE_PROTOCOL_KITTY;
        const GhosttyRenderStateImageData keys[] = {
          GHOSTTY_RENDER_STATE_IMAGE_DATA_PROTOCOL, GHOSTTY_RENDER_STATE_IMAGE_DATA_IMAGE_ID,
          GHOSTTY_RENDER_STATE_IMAGE_DATA_IMAGE_GENERATION, GHOSTTY_RENDER_STATE_IMAGE_DATA_LAYER,
          GHOSTTY_RENDER_STATE_IMAGE_DATA_Z, GHOSTTY_RENDER_STATE_IMAGE_DATA_VIEWPORT_COL,
          GHOSTTY_RENDER_STATE_IMAGE_DATA_VIEWPORT_ROW, GHOSTTY_RENDER_STATE_IMAGE_DATA_CELL_OFFSET_X,
          GHOSTTY_RENDER_STATE_IMAGE_DATA_CELL_OFFSET_Y, GHOSTTY_RENDER_STATE_IMAGE_DATA_PIXEL_WIDTH,
          GHOSTTY_RENDER_STATE_IMAGE_DATA_PIXEL_HEIGHT, GHOSTTY_RENDER_STATE_IMAGE_DATA_SOURCE_X,
          GHOSTTY_RENDER_STATE_IMAGE_DATA_SOURCE_Y, GHOSTTY_RENDER_STATE_IMAGE_DATA_SOURCE_WIDTH,
          GHOSTTY_RENDER_STATE_IMAGE_DATA_SOURCE_HEIGHT,
        };
        void *values[] = {
          &protocol, &placement.image_id, &placement.generation, &layer, &placement.z, &placement.column,
          &placement.row, &placement.offset_x, &placement.offset_y, &placement.width, &placement.height,
          &placement.source_x, &placement.source_y, &placement.source_width, &placement.source_height,
        };
        if (ghostty_render_state_image_get_multi (self->images, G_N_ELEMENTS (keys), keys, values, NULL)
              != GHOSTTY_SUCCESS
            || protocol != GHOSTTY_IMAGE_PROTOCOL_KITTY || placement.width == 0 || placement.height == 0)
          continue;
        placement.layer = layer;
        g_array_append_val (self->placements, placement);
      }
  g_array_sort (self->placements, by_z);
  g_hash_table_iter_init (&iter, self->textures);
  while (g_hash_table_iter_next (&iter, &key, NULL))
    {
      gboolean shown = FALSE;
      for (guint i = 0; i < self->placements->len && !shown; i++)
        shown = g_array_index (self->placements, ImagePlacement, i).image_id == GPOINTER_TO_UINT (key);
      if (!shown)
        g_hash_table_iter_remove (&iter);
    }
}

/* The images of @layer, in z order, cut to the grid. */
static void
draw_images (GtkGhosttyTerminal *self, GtkSnapshot *snapshot, GhosttyImageLayer layer, int cw, int ch)
{
  gboolean clipped = FALSE;

  for (guint i = 0; i < self->placements->len; i++)
    {
      const ImagePlacement *p = &g_array_index (self->placements, ImagePlacement, i);
      GdkTexture *texture;
      graphene_rect_t dest;
      int image_width, image_height;

      if (p->layer != layer || (texture = image_texture (self, p->image_id, p->generation)) == NULL)
        continue;
      if (!clipped)
        {
          gtk_snapshot_push_clip (snapshot, &GRAPHENE_RECT_INIT (0, 0, (float) (self->columns * cw),
                                                                (float) (self->n_rows * ch)));
          clipped = TRUE;
        }
      image_width = gdk_texture_get_width (texture);
      image_height = gdk_texture_get_height (texture);
      dest = GRAPHENE_RECT_INIT ((float) (p->column * cw + (int) p->offset_x),
                                 (float) (p->row * ch + (int) p->offset_y),
                                 (float) p->width, (float) p->height);
      if (p->source_x == 0 && p->source_y == 0 && p->source_width == (guint32) image_width
          && p->source_height == (guint32) image_height)
        gtk_snapshot_append_scaled_texture (snapshot, texture, GSK_SCALING_FILTER_LINEAR, &dest);
      else if (p->source_width > 0 && p->source_height > 0)
        {
          /* Part of the image: the whole of it, scaled so the part fills
           * the placement, cut to the placement. */
          float sx = dest.size.width / (float) p->source_width;
          float sy = dest.size.height / (float) p->source_height;
          gtk_snapshot_push_clip (snapshot, &dest);
          gtk_snapshot_append_scaled_texture (snapshot, texture, GSK_SCALING_FILTER_LINEAR,
                                              &GRAPHENE_RECT_INIT (dest.origin.x - (float) p->source_x * sx,
                                                                   dest.origin.y - (float) p->source_y * sy,
                                                                   (float) image_width * sx,
                                                                   (float) image_height * sy));
          gtk_snapshot_pop (snapshot);
        }
    }
  if (clipped)
    gtk_snapshot_pop (snapshot);
}

static gboolean
on_animation_frame (gpointer data)
{
  GtkGhosttyTerminal *self = data;
  self->animation_id = 0;
  gtk_widget_queue_draw (GTK_WIDGET (self));
  return G_SOURCE_REMOVE;
}

/* Animated images advance with time: once per frame, and a redraw when the
 * next one is due. */
static void
tick_animations (GtkGhosttyTerminal *self)
{
  GhosttyKittyGraphics graphics = kitty_graphics (self);
  guint64 now = (guint64) (g_get_monotonic_time () / 1000), next = 0;

  if (graphics == NULL || self->placements->len == 0
      || ghostty_kitty_graphics_animation_tick (graphics, now, &next) != GHOSTTY_SUCCESS)
    return;
  if (self->animation_id == 0)
    self->animation_id = g_timeout_add ((guint) CLAMP (next > now ? next - now : 1, 1, 1000),
                                        on_animation_frame, self);
}

static void
gtk_ghostty_terminal_snapshot (GtkWidget *widget, GtkSnapshot *snapshot)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  GhosttyRenderStateColors colors = GHOSTTY_INIT_SIZED (GhosttyRenderStateColors);
  GhosttyRenderStateDirty dirty = GHOSTTY_RENDER_STATE_DIRTY_FULL;
  GdkRGBA fg, bg;
  int cw, ch;
  guint y = 0;
  gint64 hover_y = G_MININT64 / 2;   /* the hovered link's first viewport row, above the view perhaps */

  ensure_metrics (self);
  cw = self->cell_width;
  ch = self->cell_height;

  ghostty_render_state_update (self->render_state, self->terminal);
  ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_COLORS, &colors);
  ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_DIRTY, &dirty);
  fg = rgba (colors.foreground);
  bg = rgba (colors.background);

  /* Rebuild only dirty rows; Pango shaping is the expensive part, and on
   * Windows font fallback makes it far more so. */
  ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_ROW_ITERATOR, &self->rows);
  while (ghostty_render_state_row_iterator_next (self->rows))
    {
      bool row_dirty = true;
      ghostty_render_state_row_get (self->rows, GHOSTTY_RENDER_STATE_ROW_DATA_DIRTY, &row_dirty);
      if (y >= self->row_cache->len)
        g_ptr_array_add (self->row_cache, build_row (self, &fg, &bg));
      else if (dirty == GHOSTTY_RENDER_STATE_DIRTY_FULL || row_dirty)
        {
          row_free (g_ptr_array_index (self->row_cache, y));
          g_ptr_array_index (self->row_cache, y) = build_row (self, &fg, &bg);
        }
      y++;
    }
  if (y < self->row_cache->len)
    g_ptr_array_set_size (self->row_cache, y);
  gather_images (self);
  ghostty_render_state_clean (self->render_state);

  append_rect (snapshot, &bg, 0, 0, (float) gtk_widget_get_width (widget), (float) gtk_widget_get_height (widget));
  /* The grid inside the padding (which the background above fills). */
  gtk_snapshot_save (snapshot);
  gtk_snapshot_translate (snapshot, &GRAPHENE_POINT_INIT ((float) self->padding_x, (float) self->padding_y));
  draw_images (self, snapshot, GHOSTTY_IMAGE_LAYER_BELOW_BACKGROUND, cw, ch);

  if (self->hover_row >= 0)
    {
      GhosttyTerminalScrollbar bar = { 0 };
      if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar) == GHOSTTY_SUCCESS)
        hover_y = self->hover_row - (gint64) bar.offset;
    }

  for (y = 0; y < self->row_cache->len; y++)
    {
      Row *row = g_ptr_array_index (self->row_cache, y);
      float top = (float) y * ch;
      for (guint i = 0; i < row->bgs->len; i++)
        {
          Span *span = &g_array_index (row->bgs, Span, i);
          append_rect (snapshot, &span->color, (float) (span->x * cw), top, (float) (span->n * cw), (float) ch);
        }
    }
  draw_images (self, snapshot, GHOSTTY_IMAGE_LAYER_BELOW_TEXT, cw, ch);
  for (y = 0; y < self->row_cache->len; y++)
    {
      Row *row = g_ptr_array_index (self->row_cache, y);
      float top = (float) y * ch;
      for (guint i = 0; i < row->boxes->len; i++)
        {
          BoxCell *box = &g_array_index (row->boxes, BoxCell, i);
          draw_symbol (snapshot, box->c, &box->fg, box->x * cw, (int) y * ch, cw, ch);
        }
      for (guint i = 0; i < row->runs->len; i++)
        {
          Run *run = &g_array_index (row->runs, Run, i);
          float left = (float) (run->x * cw), width = (float) (run->n * cw);
          draw_layout (snapshot, run->layout, &run->fg, left, top, run->scale);
          float under = top + (float) (self->ascent + 2);
          if (run->underline)
            append_rect (snapshot, &run->fg, left, under, width, 1);
          else
            {
              /* The hovered link solid, as VTE draws it; OSC 8 links dashed. */
              int from = run->x, to = run->x;  /* the hovered part, if any */
              if (hover_y >= 0 - (gint64) self->hover_rows && (gint64) y >= hover_y
                  && (gint64) y < hover_y + self->hover_rows && self->hover_row >= 0)
                {
                  int first = (gint64) y == hover_y ? (int) self->hover_start : 0;
                  int last = (gint64) y == hover_y + self->hover_rows - 1 ? (int) self->hover_end : (int) self->columns;
                  from = CLAMP (first, run->x, run->x + run->n);
                  to = CLAMP (last, from, run->x + run->n);
                  append_rect (snapshot, &run->fg, (float) (from * cw), under, (float) ((to - from) * cw), 1);
                }
              if (run->hyperlink)
                {
                  append_dashes (snapshot, &run->fg, left, under, (float) ((from - run->x) * cw));
                  append_dashes (snapshot, &run->fg, (float) (to * cw), under,
                                 (float) ((run->x + run->n - to) * cw));
                }
            }
          if (run->strike)
            append_rect (snapshot, &run->fg, left, top + (float) (ch / 2), width, 1);
          if (run->overline)
            append_rect (snapshot, &run->fg, left, top + 1, width, 1);
        }
    }
  draw_images (self, snapshot, GHOSTTY_IMAGE_LAYER_ABOVE_TEXT, cw, ch);
  if (!draw_preedit (self, snapshot, &fg, &bg))
    draw_cursor (self, snapshot, &colors, &fg, &bg);
  gtk_snapshot_restore (snapshot);
  tick_animations (self);
}

/* ---------------------------------------------------------------- input */

static GhosttyMods
mods_from_state (GdkModifierType state)
{
  GhosttyMods mods = 0;
  if (state & GDK_SHIFT_MASK)
    mods |= GHOSTTY_MODS_SHIFT;
  if (state & GDK_CONTROL_MASK)
    mods |= GHOSTTY_MODS_CTRL;
  if (state & GDK_ALT_MASK)
    mods |= GHOSTTY_MODS_ALT;
  if (state & GDK_SUPER_MASK)
    mods |= GHOSTTY_MODS_SUPER;
#ifdef __APPLE__
  if (state & GDK_META_MASK)   /* Command */
    mods |= GHOSTTY_MODS_SUPER;
#endif
  if (state & GDK_LOCK_MASK)
    mods |= GHOSTTY_MODS_CAPS_LOCK;
  return mods;
}

static gboolean
is_modifier_key (guint keyval)
{
  switch (keyval)
    {
    case GDK_KEY_Shift_L: case GDK_KEY_Shift_R: case GDK_KEY_Control_L: case GDK_KEY_Control_R:
    case GDK_KEY_Alt_L: case GDK_KEY_Alt_R: case GDK_KEY_Meta_L: case GDK_KEY_Meta_R:
    case GDK_KEY_Super_L: case GDK_KEY_Super_R: case GDK_KEY_Hyper_L: case GDK_KEY_Hyper_R:
    case GDK_KEY_ISO_Level3_Shift: case GDK_KEY_Caps_Lock: case GDK_KEY_Num_Lock: case GDK_KEY_Scroll_Lock:
      return TRUE;
    default:
      return FALSE;
    }
}

/* A modifier or lock key by itself, which kitty's "report all keys" tells programs of. */
static GhosttyKey
modifier_key (guint keyval)
{
  switch (keyval)
    {
    case GDK_KEY_Shift_L: return GHOSTTY_KEY_SHIFT_LEFT;
    case GDK_KEY_Shift_R: return GHOSTTY_KEY_SHIFT_RIGHT;
    case GDK_KEY_Control_L: return GHOSTTY_KEY_CONTROL_LEFT;
    case GDK_KEY_Control_R: return GHOSTTY_KEY_CONTROL_RIGHT;
    case GDK_KEY_Alt_L: return GHOSTTY_KEY_ALT_LEFT;
    case GDK_KEY_Alt_R: return GHOSTTY_KEY_ALT_RIGHT;
    case GDK_KEY_Super_L: return GHOSTTY_KEY_META_LEFT;
    case GDK_KEY_Super_R: return GHOSTTY_KEY_META_RIGHT;
#ifdef __APPLE__
    case GDK_KEY_Meta_L: return GHOSTTY_KEY_META_LEFT;   /* Command */
    case GDK_KEY_Meta_R: return GHOSTTY_KEY_META_RIGHT;
#endif
    case GDK_KEY_Caps_Lock: return GHOSTTY_KEY_CAPS_LOCK;
    case GDK_KEY_Num_Lock: return GHOSTTY_KEY_NUM_LOCK;
    case GDK_KEY_Scroll_Lock: return GHOSTTY_KEY_SCROLL_LOCK;
    default: return GHOSTTY_KEY_UNIDENTIFIED;
    }
}

/* The modifier a key is, with its side: GDK's state has it only after the
 * press, and still at the release. */
static GhosttyMods
own_modifier (GhosttyKey key, GhosttyMods *side)
{
  *side = 0;
  switch (key)
    {
    case GHOSTTY_KEY_SHIFT_RIGHT: *side = GHOSTTY_MODS_SHIFT_SIDE; return GHOSTTY_MODS_SHIFT;
    case GHOSTTY_KEY_SHIFT_LEFT: return GHOSTTY_MODS_SHIFT;
    case GHOSTTY_KEY_CONTROL_RIGHT: *side = GHOSTTY_MODS_CTRL_SIDE; return GHOSTTY_MODS_CTRL;
    case GHOSTTY_KEY_CONTROL_LEFT: return GHOSTTY_MODS_CTRL;
    case GHOSTTY_KEY_ALT_RIGHT: *side = GHOSTTY_MODS_ALT_SIDE; return GHOSTTY_MODS_ALT;
    case GHOSTTY_KEY_ALT_LEFT: return GHOSTTY_MODS_ALT;
    case GHOSTTY_KEY_META_RIGHT: *side = GHOSTTY_MODS_SUPER_SIDE; return GHOSTTY_MODS_SUPER;
    case GHOSTTY_KEY_META_LEFT: return GHOSTTY_MODS_SUPER;
    default: return 0;
    }
}

/* The key at a place on the keyboard, mostly for those that type characters: named
 * by what a US keyboard has there. On a Cyrillic, Greek or Persian layout
 * this is how Ctrl and the key marked C is still Ctrl+C. */
static GhosttyKey
physical_key (guint keycode)
{
#if defined (G_OS_WIN32)
  /* Virtual key codes: letters and digits are their own. */
  if (keycode >= 'A' && keycode <= 'Z')
    return (GhosttyKey) (GHOSTTY_KEY_A + (keycode - 'A'));
  if (keycode >= '0' && keycode <= '9')
    return (GhosttyKey) (GHOSTTY_KEY_DIGIT_0 + (keycode - '0'));
  return GHOSTTY_KEY_UNIDENTIFIED;
#else
  static const struct { guint first; const char *characters; } rows[] = {
#ifdef __APPLE__
    { 0, "asdfhgzxcv" }, { 11, "bqweryt123465=97-80]ou[ip" }, { 37, "lj'k;\\,/nm." }, { 50, "`" },
#else   /* evdev's codes and 8, on X11 and Wayland alike */
    { 10, "1234567890-=" }, { 24, "qwertyuiop[]" }, { 38, "asdfghjkl;'`" }, { 51, "\\zxcvbnm,./" },
#endif
  };
#ifndef __APPLE__
  /* F13 to F18, which keyboard maps name XF86Tools, XF86Launch5 and so on.
   * Not the ones after: laptops have their touchpad and microphone there. */
  if (keycode >= 191 && keycode <= 196)
    return (GhosttyKey) (GHOSTTY_KEY_F13 + (keycode - 191));
#endif
  for (guint i = 0; i < G_N_ELEMENTS (rows); i++)
    if (keycode >= rows[i].first && keycode < rows[i].first + strlen (rows[i].characters))
      return gtk_ghostty_key_from_name (gdk_keyval_name (
        gdk_unicode_to_keyval ((guchar) rows[i].characters[keycode - rows[i].first])));
  return GHOSTTY_KEY_UNIDENTIFIED;
#endif
}

/* The keyval of the physical key without modifiers (kitty's unshifted codepoint). */
/* GTK's macOS backend reports Option as layout group 1, so the key's text
 * already is what Option makes of it ("¬" for Option+L, "|" for
 * Option+Shift+L on a French layout). Elsewhere the group is the active
 * keyboard layout and Alt never changes the text. */
static gboolean
option_is_group (GdkDisplay *display)
{
#ifdef GDK_WINDOWING_MACOS
  return GDK_IS_MACOS_DISPLAY (display);
#else
  (void) display;
  return FALSE;
#endif
}

/* Whether this Alt/Option is meant as Alt (Meta), per option-as-alt. */
static gboolean
option_means_alt (GtkGhosttyTerminal *self)
{
  switch (self->option_as_alt)
    {
    case GTK_GHOSTTY_OPTION_AS_ALT_ALWAYS: return TRUE;
    case GTK_GHOSTTY_OPTION_AS_ALT_LEFT: return !self->alt_right;
    case GTK_GHOSTTY_OPTION_AS_ALT_RIGHT: return self->alt_right;
    case GTK_GHOSTTY_OPTION_AS_ALT_NEVER:
    default: return FALSE;
    }
}

/* Whether Option turned this key into the text it carries (macOS only):
 * the same key without Option gives something else. */
static gboolean
option_made_text (GtkEventController *controller, guint keycode, GdkModifierType state, gunichar text)
{
  GtkWidget *widget = gtk_event_controller_get_widget (controller);
  GdkDisplay *display = gtk_widget_get_display (widget);
  guint plain = 0;
  if (text == 0 || keycode == 0 || !option_is_group (display))
    return FALSE;
  if (!gdk_display_translate_key (display, keycode, state & (GDK_SHIFT_MASK | GDK_LOCK_MASK), 0,
                                  &plain, NULL, NULL, NULL))
    return FALSE;
  return gdk_keyval_to_unicode (plain) != text;
}

static guint
base_keyval (GtkEventController *controller, guint keycode, guint keyval)
{
  GdkEvent *event = gtk_event_controller_get_current_event (controller);
  GdkDisplay *display = gtk_widget_get_display (gtk_event_controller_get_widget (controller));
  guint base = 0;
  int group = event != NULL ? (int) gdk_key_event_get_layout (event) : 0;
  if (option_is_group (display))
    group = 0;  /* the key without Option: Option+B is "b", not "∫" */
  if (keycode != 0 && gdk_display_translate_key (display, keycode, 0, group, &base, NULL, NULL, NULL))
    return base;
  return gdk_keyval_to_lower (keyval);
}

/* Encodes one key event with libghostty's encoder, which follows the
 * protocol the program asked for (legacy, or kitty with its flags). @utf8
 * is the text the key produced, from the input method when it committed
 * one; releases carry none. FALSE for a key it has nothing for, so the
 * event can go on to the application. */
static gboolean
encode_key (GtkGhosttyTerminal *self, GtkEventController *controller, guint keyval, guint keycode,
            GdkModifierType state, GhosttyKeyAction action, const char *utf8)
{
  GhosttyKeyEvent event = NULL;
  GhosttyKey key;
  GhosttyMods mods, own, own_side;
  gunichar text = 0, unshifted;
  gboolean option_text;
  GhosttyMods consumed;
  GhosttyOptionAsAlt as_alt;
  char own_utf8[8];
  size_t utf8_len = 0;
  uint8_t buf[128];
  size_t written = 0;
  GhosttyResult result;

  /* Backspace and Delete as set (not with Control, which programs read). */
  if (action != GHOSTTY_KEY_ACTION_RELEASE && !(state & GDK_CONTROL_MASK))
    {
      GtkGhosttyEraseBinding binding = GTK_GHOSTTY_ERASE_AUTO;
      if (keyval == GDK_KEY_BackSpace)
        binding = self->backspace_binding;
      else if (keyval == GDK_KEY_Delete || keyval == GDK_KEY_KP_Delete)
        binding = self->delete_binding;
      if (binding != GTK_GHOSTTY_ERASE_AUTO)
        {
          GString *out = g_string_new ((state & GDK_ALT_MASK) ? "\033" : "");
          g_string_append (out, binding == GTK_GHOSTTY_ERASE_ASCII_BACKSPACE ? "\010"
                                : binding == GTK_GHOSTTY_ERASE_ASCII_DELETE ? "\177" : "\033[3~");
          if (self->scroll_on_keystroke)
            scroll_to_bottom (self);
          restart_blink (self);
          emit_input (self, (const guint8 *) out->str, out->len);
          g_string_free (out, TRUE);
          return TRUE;
        }
    }

  key = is_modifier_key (keyval) ? modifier_key (keyval) : gtk_ghostty_key_from_name (gdk_keyval_name (keyval));
  mods = mods_from_state (state);
  {
    GdkEvent *current = gtk_event_controller_get_current_event (controller);
    GdkDevice *device = current != NULL ? gdk_event_get_device (current) : NULL;
    if (device != NULL && gdk_device_get_num_lock_state (device))
      mods |= GHOSTTY_MODS_NUM_LOCK;
  }
  if ((mods & GHOSTTY_MODS_ALT) && self->alt_right)
    mods |= GHOSTTY_MODS_ALT_SIDE;
  own = own_modifier (key, &own_side);
  if (own != 0)
    mods = action == GHOSTTY_KEY_ACTION_RELEASE ? mods & ~own : mods | own | own_side;
  if (utf8 != NULL && utf8[0] != '\0')
    text = g_utf8_get_char (utf8);
  else
    text = gdk_keyval_to_unicode (keyval);   /* of a release too: kitty's shifted key */
  if (text < 0x20 || text == 0x7f)
    text = 0;  /* control characters are the encoder's job */
#ifdef __APPLE__
  /* Command and a letter is a shortcut, also one that nothing has: no text. */
  if (state & GDK_META_MASK)
    {
      text = 0;
      utf8 = NULL;
    }
#endif
#ifdef G_OS_WIN32
  /* Windows reports AltGr as Ctrl+Alt: AltGr+Q on a German layout is "@",
   * which must reach the program as text, not as Ctrl+Alt+@. Elsewhere AltGr
   * is its own level (ISO_Level3_Shift), and Ctrl+Alt is meant as such.
   * Space is never an AltGr character: Ctrl+Alt+Space stays ESC NUL. */
  if ((mods & GHOSTTY_MODS_CTRL) && (mods & GHOSTTY_MODS_ALT) && text != 0 && text != ' '
      && !g_unichar_isalpha (text) && g_unichar_isprint (text))
    mods &= ~(GHOSTTY_MODS_CTRL | GHOSTTY_MODS_ALT);
#endif
  if (key == GHOSTTY_KEY_UNIDENTIFIED && text == 0 && !is_modifier_key (keyval))
    key = physical_key (keycode);
  if (key == GHOSTTY_KEY_UNIDENTIFIED && text == 0)
    return FALSE;
  if (text != 0)
    {
      if (utf8 == NULL || utf8[0] == '\0')
        {
          own_utf8[g_unichar_to_utf8 (text, own_utf8)] = '\0';
          utf8 = own_utf8;
        }
      utf8_len = strlen (utf8);
    }
  unshifted = gdk_keyval_to_unicode (base_keyval (controller, keycode, keyval));
  option_text = (mods & GHOSTTY_MODS_ALT) && option_made_text (controller, keycode, state, text);
  /* Option as Alt: the program gets Alt plus the key, so name the key by
   * what it is without Option (Option+B is Alt+B, not the key for "∫"). */
  if (option_text && option_means_alt (self) && key == GHOSTTY_KEY_UNIDENTIFIED)
    key = gtk_ghostty_key_from_name (gdk_keyval_name (base_keyval (controller, keycode, keyval)));
  /* A character no key is named after: by its place. */
  if (key == GHOSTTY_KEY_UNIDENTIFIED && !option_text && !is_modifier_key (keyval))
    key = physical_key (keycode);

  if (ghostty_key_event_new (NULL, &event) != GHOSTTY_SUCCESS)
    return FALSE;
  ghostty_key_event_set_action (event, action);
  ghostty_key_event_set_key (event, key);
  ghostty_key_event_set_mods (event, mods);
  /* Shift produced the text ('A', '!'): consumed, or kitty sends CSI 97;2u.
   * So did Option when it typed a character rather than acting as Alt, or
   * kitty programs would get Alt+| for a "|" (GH mfat/sshpilot#737). */
  consumed = text != 0 ? (mods & GHOSTTY_MODS_SHIFT) : 0;
  if (option_text && !option_means_alt (self))
    consumed |= GHOSTTY_MODS_ALT | (mods & GHOSTTY_MODS_ALT_SIDE);
  ghostty_key_event_set_consumed_mods (event, consumed);
  if (unshifted >= 0x20)
    ghostty_key_event_set_unshifted_codepoint (event, unshifted);
  if (utf8_len > 0)
    ghostty_key_event_set_utf8 (event, (GhosttyString) { (const uint8_t *) utf8, utf8_len });

  ghostty_key_encoder_set_from_terminal (self->key_encoder, self->terminal);
  if (self->legacy_keyboard)
    {
      /* ConPTY forwards a program's kitty request but cannot parse kitty keys. */
      GhosttyKittyKeyFlags flags = GHOSTTY_KITTY_KEY_DISABLED;
      ghostty_key_encoder_set (self->key_encoder, GHOSTTY_KEY_ENCODER_OPT_KITTY_FLAGS, &flags);
    }
  /* Only a macOS build of libghostty-vt reads this. */
  as_alt = (GhosttyOptionAsAlt) self->option_as_alt;
  ghostty_key_encoder_set (self->key_encoder, GHOSTTY_KEY_ENCODER_OPT_MACOS_OPTION_AS_ALT, &as_alt);
  result = ghostty_key_encoder_encode (self->key_encoder, event, buf, sizeof buf, &written);
  if (written > 0 && action != GHOSTTY_KEY_ACTION_RELEASE)
    {
      if (self->scroll_on_keystroke)
        scroll_to_bottom (self);  /* typing jumps back to the prompt */
      restart_blink (self);
    }
  if (result == GHOSTTY_SUCCESS)
    emit_input (self, buf, written);
  else if (result == GHOSTTY_OUT_OF_SPACE)
    {
      uint8_t *big = g_malloc (written);
      if (ghostty_key_encoder_encode (self->key_encoder, event, big, written, &written) == GHOSTTY_SUCCESS)
        emit_input (self, big, written);
      g_free (big);
    }
  ghostty_key_event_free (event);
  /* A modifier alone is the application's too, unless the program wanted it. */
  return written > 0 || !is_modifier_key (keyval);
}

static gboolean
preedit_active (GtkGhosttyTerminal *self)
{
  return self->preedit != NULL && self->preedit[0] != '\0';
}

/* The input method sees every key first. A key it composes with (dead keys,
 * CJK) stays with it and the result goes out as text; a plain character it
 * merely passes through is encoded as a key, so a program that asked for the
 * kitty protocol gets kitty sequences and not raw text (issue #1). */
static gboolean
filter_through_im (GtkGhosttyTerminal *self, GtkEventController *controller, gboolean *raw_sent, char **text)
{
  GdkEvent *event = gtk_event_controller_get_current_event (controller);
  gboolean composing = preedit_active (self), handled;
  *raw_sent = FALSE;
  *text = NULL;
  if (event == NULL)
    return FALSE;
  self->key_commit = g_string_new (NULL);
  handled = gtk_im_context_filter_keypress (self->im, event);
  if (self->key_commit->len > 0)
    {
      /* Passed through means the input method committed exactly what the
       * key types by itself. Anything else (an e key committing é after a
       * dead key; a whole word) it composed. Not every input method shows a
       * preedit while composing, so that alone cannot tell. */
      gunichar own = gdk_keyval_to_unicode (gdk_key_event_get_keyval (event));
      gboolean passed_through = g_utf8_strlen (self->key_commit->str, -1) == 1
                                && g_utf8_get_char (self->key_commit->str) == own;
      if (composing || !passed_through)
        {
          /* A finished composition: text, as the input method meant it. */
          if (self->scroll_on_keystroke)
            scroll_to_bottom (self);
          emit_input (self, (const guint8 *) self->key_commit->str, self->key_commit->len);
          *raw_sent = TRUE;
        }
      else
        *text = g_strdup (self->key_commit->str);
    }
  g_string_free (self->key_commit, TRUE);
  self->key_commit = NULL;
  return handled;
}

static gboolean
key_is_held (GtkGhosttyTerminal *self, guint keycode)
{
  for (guint i = 0; i < self->held_keys->len; i++)
    if (g_array_index (self->held_keys, guint, i) == keycode)
      return TRUE;
  return FALSE;
}

static void
key_released (GtkGhosttyTerminal *self, guint keycode)
{
  for (guint i = 0; i < self->held_keys->len; i++)
    if (g_array_index (self->held_keys, guint, i) == keycode)
      {
        g_array_remove_index_fast (self->held_keys, i);
        return;
      }
}

/* The modifiers held once @keyval is pressed or released, for the pointer. */
static void
note_modifiers (GtkGhosttyTerminal *self, guint keyval, GdkModifierType state, gboolean pressed)
{
  GhosttyMods side, own = own_modifier (modifier_key (keyval), &side);
  GhosttyMods mods = pressed ? mods_from_state (state) | own : mods_from_state (state) & ~own;

  mods &= GHOSTTY_MODS_SHIFT | GHOSTTY_MODS_CTRL | GHOSTTY_MODS_ALT | GHOSTTY_MODS_SUPER;
  if (own == 0 || mods == self->pointer_mods)
    return;
  self->pointer_mods = mods;
  update_pointer (self);
}

static gboolean
on_key_pressed (GtkEventControllerKey *controller, guint keyval, guint keycode,
                GdkModifierType state, GtkGhosttyTerminal *self)
{
  gboolean raw_sent, repeat, handled;
  char *text = NULL;

  note_modifiers (self, keyval, state, TRUE);
  if (filter_through_im (self, GTK_EVENT_CONTROLLER (controller), &raw_sent, &text) && text == NULL)
    return TRUE;  /* composing, or the composition already went out */
  if (raw_sent)
    {
      g_free (text);
      return TRUE;
    }
  if (is_modifier_key (keyval))
    {
      if (keyval == GDK_KEY_Alt_L || keyval == GDK_KEY_Alt_R || keyval == GDK_KEY_Meta_L
          || keyval == GDK_KEY_Meta_R)
        self->alt_right = keyval == GDK_KEY_Alt_R || keyval == GDK_KEY_Meta_R;
      g_clear_pointer (&text, g_free);
    }
  repeat = key_is_held (self, keycode);
  handled = encode_key (self, GTK_EVENT_CONTROLLER (controller), keyval, keycode, state,
                        repeat ? GHOSTTY_KEY_ACTION_REPEAT : GHOSTTY_KEY_ACTION_PRESS, text);
  if (handled && !repeat)
    g_array_append_val (self->held_keys, keycode);
  g_free (text);
  return handled;
}

static void
on_key_released (GtkEventControllerKey *controller, guint keyval, guint keycode,
                 GdkModifierType state, GtkGhosttyTerminal *self)
{
  gboolean raw_sent, was_held = key_is_held (self, keycode);
  char *text = NULL;

  note_modifiers (self, keyval, state, FALSE);
  filter_through_im (self, GTK_EVENT_CONTROLLER (controller), &raw_sent, &text);
  g_free (text);
  key_released (self, keycode);
  /* Only keys whose press went out get a release (the encoder sends it only
   * when the program asked for event types). */
  if (was_held && !raw_sent)
    encode_key (self, GTK_EVENT_CONTROLLER (controller), keyval, keycode, state,
                GHOSTTY_KEY_ACTION_RELEASE, NULL);
}

static void
on_im_commit (GtkIMContext *im, const char *text, GtkGhosttyTerminal *self)
{
  if (self->key_commit != NULL)
    {
      /* Committed while filtering a key: the key handler decides. */
      g_string_append (self->key_commit, text);
      return;
    }
  if (self->scroll_on_keystroke)
    scroll_to_bottom (self);
  emit_input (self, (const guint8 *) text, strlen (text));
}

static void
send_focus (GtkGhosttyTerminal *self, GhosttyFocusEvent event)
{
  GhosttyTerminalModeConfig mode = { ghostty_mode_new (1004, false), false };
  uint8_t buf[8];
  size_t written = 0;
  if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_MODE, &mode) != GHOSTTY_SUCCESS || !mode.value)
    return;
  if (ghostty_focus_encode (event, buf, sizeof buf, &written) == GHOSTTY_SUCCESS)
    emit_input (self, buf, written);
}

static void
on_focus_enter (GtkEventControllerFocus *controller, GtkGhosttyTerminal *self)
{
  self->focused = TRUE;
  restart_blink (self);
  gtk_im_context_focus_in (self->im);
  send_focus (self, GHOSTTY_FOCUS_GAINED);
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

static void
on_focus_leave (GtkEventControllerFocus *controller, GtkGhosttyTerminal *self)
{
  self->focused = FALSE;
  if (self->pointer_mods != 0)
    {
      self->pointer_mods = 0;   /* their release goes elsewhere */
      update_pointer (self);
    }
  restart_blink (self);  /* stops: no blinking without focus */
  gtk_im_context_reset (self->im);   /* half a composition does not wait here */
  gtk_im_context_focus_out (self->im);
  send_focus (self, GHOSTTY_FOCUS_LOST);
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

/* -------------------------------------------------------------- scrolling */

/* ------------------------------------------------------- accessibility */

/* How many columns of a row that goes on in the next hold what was printed:
 * all, or all but the last where a wide character had no room. */
static guint
wrapped_columns (GtkGhosttyTerminal *self, const GhosttyGridRef *last)
{
  GhosttyCell cell;
  GhosttyCellWide wide = GHOSTTY_CELL_WIDE_NARROW;

  if (ghostty_grid_ref_cell (last, &cell) == GHOSTTY_SUCCESS)
    ghostty_cell_get (cell, GHOSTTY_CELL_DATA_WIDE, &wide);
  return self->columns - (wide == GHOSTTY_CELL_WIDE_SPACER_HEAD ? 1 : 0);
}

/* Tells assistive technologies what is on screen now; see
 * gtk-ghostty-accessible.c. */
static void
update_accessible (GtkGhosttyTerminal *self)
{
  GtkGhosttyAccessibleRow *rows = g_new0 (GtkGhosttyAccessibleRow, self->n_rows);
  GhosttyTerminalScrollbar bar = { 0 };
  uint16_t cursor_x = 0, cursor_y = 0;
  bool pending_wrap = false;
  gint64 caret_row;

  for (guint i = 0; i < self->n_rows; i++)
    {
      GhosttyPoint start = { GHOSTTY_POINT_TAG_VIEWPORT }, end = { GHOSTTY_POINT_TAG_VIEWPORT };
      GhosttySelection range = { 0 };
      GhosttyRow row;
      bool wrapped = false;
      start.value.coordinate.y = end.value.coordinate.y = i;
      end.value.coordinate.x = (uint16_t) (self->columns - 1);
      if (ghostty_terminal_grid_ref (self->terminal, start, &range.start) == GHOSTTY_SUCCESS
          && ghostty_terminal_grid_ref (self->terminal, end, &range.end) == GHOSTTY_SUCCESS)
        {
          rows[i].text = format_range (self, &range, GHOSTTY_FORMATTER_FORMAT_PLAIN, false);
          if (ghostty_grid_ref_row (&range.start, &row) == GHOSTTY_SUCCESS)
            ghostty_row_get (row, GHOSTTY_ROW_DATA_WRAP, &wrapped);
        }
      if (rows[i].text == NULL)
        rows[i].text = g_strdup ("");
      rows[i].wrapped = wrapped;
      rows[i].columns = wrapped ? wrapped_columns (self, &range.end) : self->columns;
    }
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar);
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_X, &cursor_x);
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_Y, &cursor_y);
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_PENDING_WRAP, &pending_wrap);
  /* The cursor is in the last rows; the view may be further up. */
  caret_row = (gint64) bar.total - self->n_rows + cursor_y - (gint64) bar.offset;
  if (caret_row < 0 || caret_row >= self->n_rows)
    caret_row = -1;
  gtk_ghostty_accessible_update (self->accessible, GTK_ACCESSIBLE_TEXT (self), rows, self->n_rows,
                                 (int) caret_row, (guint) cursor_x + (pending_wrap ? 1 : 0));
  for (guint i = 0; i < self->n_rows; i++)
    g_free (rows[i].text);
  g_free (rows);
  self->accessible_filled = TRUE;
}

static gboolean
on_accessible_update (gpointer data)
{
  GtkGhosttyTerminal *self = data;
  self->accessible_id = 0;
  update_accessible (self);
  return G_SOURCE_REMOVE;
}

/* After output, scrolling or a resize. Not at once: output comes in many
 * small pieces, and each costs a look at every row. */
static void
queue_accessible_update (GtkGhosttyTerminal *self)
{
  if (self->accessible_id == 0 && gtk_widget_get_mapped (GTK_WIDGET (self)))
    self->accessible_id = g_timeout_add (ACCESSIBLE_DELAY_MS, on_accessible_update, self);
}

static GtkGhosttyAccessible *
accessible_text (GtkAccessibleText *widget)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  if (!self->accessible_filled)
    update_accessible (self);
  return self->accessible;
}

static GBytes *
accessible_get_contents (GtkAccessibleText *widget, unsigned int start, unsigned int end)
{
  return gtk_ghostty_accessible_get_contents (accessible_text (widget), start, end);
}

static GBytes *
accessible_get_contents_at (GtkAccessibleText *widget, unsigned int offset, GtkAccessibleTextGranularity granularity,
                            unsigned int *start, unsigned int *end)
{
  return gtk_ghostty_accessible_get_contents_at (accessible_text (widget), offset, granularity, start, end);
}

static unsigned int
accessible_get_caret_position (GtkAccessibleText *widget)
{
  return gtk_ghostty_accessible_get_caret (accessible_text (widget));
}

static gboolean
accessible_get_selection (GtkAccessibleText *widget, gsize *n_ranges, GtkAccessibleTextRange **ranges)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  GtkGhosttyAccessible *text = accessible_text (widget);
  GhosttySelection selection = { 0 };
  GhosttyTerminalScrollbar bar = { 0 };
  GhosttyPointCoordinate a, b;
  gint64 first, last;
  guint start, end;

  if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SELECTION, &selection) != GHOSTTY_SUCCESS
      || ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar) != GHOSTTY_SUCCESS
      || ghostty_terminal_point_from_grid_ref (self->terminal, &selection.start, GHOSTTY_POINT_TAG_SCREEN, &a)
         != GHOSTTY_SUCCESS
      || ghostty_terminal_point_from_grid_ref (self->terminal, &selection.end, GHOSTTY_POINT_TAG_SCREEN, &b)
         != GHOSTTY_SUCCESS)
    return FALSE;
  if (a.y > b.y || (a.y == b.y && a.x > b.x))
    {
      GhosttyPointCoordinate c = a;
      a = b;
      b = c;
    }
  /* The part of it that is in view. */
  first = (gint64) a.y - (gint64) bar.offset;
  last = (gint64) b.y - (gint64) bar.offset;
  if (last < 0 || first >= self->n_rows)
    return FALSE;
  start = first < 0 ? 0 : gtk_ghostty_accessible_get_offset (text, (guint) first, a.x, FALSE);
  end = last >= self->n_rows ? gtk_ghostty_accessible_get_offset (text, G_MAXUINT, 0, FALSE)
                             : gtk_ghostty_accessible_get_offset (text, (guint) last, b.x, TRUE);
  if (end <= start)
    return FALSE;
  *n_ranges = 1;
  if (ranges != NULL)
    {
      *ranges = g_new (GtkAccessibleTextRange, 1);
      (*ranges)[0].start = start;
      (*ranges)[0].length = end - start;
    }
  return TRUE;
}

static gboolean
accessible_get_attributes (GtkAccessibleText *widget, unsigned int offset, gsize *n_ranges,
                           GtkAccessibleTextRange **ranges, char ***names, char ***values)
{
  *n_ranges = 0;
  return FALSE;
}

#if GTK_CHECK_VERSION (4, 16, 0)
static gboolean
accessible_get_extents (GtkAccessibleText *widget, unsigned int start, unsigned int end, graphene_rect_t *extents)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  GdkRectangle cells;
  if (!gtk_ghostty_accessible_get_cells (accessible_text (widget), start, end, &cells))
    return FALSE;
  graphene_rect_init (extents, (float) (self->padding_x + (guint) (cells.x * self->cell_width)),
                      (float) (self->padding_y + (guint) (cells.y * self->cell_height)),
                      (float) (cells.width * self->cell_width), (float) (cells.height * self->cell_height));
  return TRUE;
}

static gboolean
accessible_get_offset (GtkAccessibleText *widget, const graphene_point_t *point, unsigned int *offset)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  double x = point->x, y = point->y;
  guint column, row;
  to_grid (self, &x, &y);
  viewport_cell (self, x, y, &column, &row);
  *offset = gtk_ghostty_accessible_get_offset (accessible_text (widget), row, column, FALSE);
  return TRUE;
}
#endif

static void
accessible_text_init (GtkAccessibleTextInterface *iface)
{
  iface->get_contents = accessible_get_contents;
  iface->get_contents_at = accessible_get_contents_at;
  iface->get_caret_position = accessible_get_caret_position;
  iface->get_selection = accessible_get_selection;
  iface->get_attributes = accessible_get_attributes;
#if GTK_CHECK_VERSION (4, 16, 0)
  iface->get_extents = accessible_get_extents;
  iface->get_offset = accessible_get_offset;
#endif
}

static void
gtk_ghostty_terminal_map (GtkWidget *widget)
{
  GTK_WIDGET_CLASS (gtk_ghostty_terminal_parent_class)->map (widget);
  queue_accessible_update (GTK_GHOSTTY_TERMINAL (widget));
}

static void
update_adjustment (GtkGhosttyTerminal *self)
{
  GhosttyTerminalScrollbar bar = { 0 };
  queue_accessible_update (self);
  if (self->vadjustment == NULL
      || ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar) != GHOSTTY_SUCCESS)
    return;
  self->syncing_adjustment = TRUE;
  gtk_adjustment_configure (self->vadjustment, (double) bar.offset, 0, (double) bar.total, 1,
                            (double) bar.len, (double) bar.len);
  self->syncing_adjustment = FALSE;
}

static void
scroll_viewport (GtkGhosttyTerminal *self, GhosttyTerminalScrollViewport behavior)
{
  ghostty_terminal_scroll_viewport (self->terminal, behavior);
  update_adjustment (self);
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

static void
on_vadjustment_changed (GtkAdjustment *adjustment, GtkGhosttyTerminal *self)
{
  GhosttyTerminalScrollViewport behavior = { GHOSTTY_TERMINAL_SCROLL_VIEWPORT_ROW };
  if (self->syncing_adjustment)
    return;
  behavior.value.row = (size_t) MAX (0.0, gtk_adjustment_get_value (adjustment) + 0.5);
  scroll_viewport (self, behavior);
}

static void
set_adjustment (GtkGhosttyTerminal *self, GtkAdjustment **slot, GtkAdjustment *adjustment, gboolean vertical)
{
  if (adjustment == NULL)
    adjustment = gtk_adjustment_new (0, 0, 0, 0, 0, 0);
  if (*slot == adjustment)
    return;
  if (*slot != NULL)
    {
      g_signal_handlers_disconnect_by_data (*slot, self);
      g_object_unref (*slot);
    }
  *slot = g_object_ref_sink (adjustment);
  if (vertical)
    {
      g_signal_connect (adjustment, "value-changed", G_CALLBACK (on_vadjustment_changed), self);
      update_adjustment (self);
    }
}

static gboolean
viewport_active (GtkGhosttyTerminal *self)
{
  bool active = true;
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_VIEWPORT_ACTIVE, &active);
  return active;
}

static void
scroll_to_bottom (GtkGhosttyTerminal *self)
{
  GhosttyTerminalScrollViewport behavior = { GHOSTTY_TERMINAL_SCROLL_VIEWPORT_BOTTOM };
  if (!viewport_active (self))
    scroll_viewport (self, behavior);
}

/* -------------------------------------------------------------- pointer */

static gboolean
mode_enabled (GtkGhosttyTerminal *self, GhosttyMode mode)
{
  GhosttyTerminalModeConfig config = { mode, false };
  return ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_MODE, &config) == GHOSTTY_SUCCESS
         && config.value;
}

static gboolean
reporting_mouse (GtkGhosttyTerminal *self, GdkModifierType state)
{
  bool tracking = false;
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_MOUSE_TRACKING, &tracking);
  /* Shift bypasses reporting so text can still be selected (xterm convention). */
  return tracking && !(state & GDK_SHIFT_MASK);
}

/* Widget coordinates to the grid's (inside the padding): every pointer
 * position is turned once, where it comes in. */
static void
to_grid (GtkGhosttyTerminal *self, double *x, double *y)
{
  *x -= self->padding_x;
  *y -= self->padding_y;
}

static void
viewport_cell (GtkGhosttyTerminal *self, double x, double y, guint *column, guint *row)
{
  *column = (guint) CLAMP (x / MAX (1, self->cell_width), 0, (double) self->columns - 1);
  *row = (guint) CLAMP (y / MAX (1, self->cell_height), 0, (double) self->n_rows - 1);
}

static gboolean
viewport_ref (GtkGhosttyTerminal *self, double x, double y, GhosttyGridRef *ref)
{
  GhosttyPoint point = { GHOSTTY_POINT_TAG_VIEWPORT };
  guint column, row;
  viewport_cell (self, x, y, &column, &row);
  point.value.coordinate.x = (uint16_t) column;
  point.value.coordinate.y = row;
  memset (ref, 0, sizeof *ref);
  return ghostty_terminal_grid_ref (self->terminal, point, ref) == GHOSTTY_SUCCESS;
}

static GhosttyMouseButton
mouse_button (guint gdk_button)
{
  switch (gdk_button)
    {
    case GDK_BUTTON_PRIMARY: return GHOSTTY_MOUSE_BUTTON_LEFT;
    case GDK_BUTTON_MIDDLE: return GHOSTTY_MOUSE_BUTTON_MIDDLE;
    case GDK_BUTTON_SECONDARY: return GHOSTTY_MOUSE_BUTTON_RIGHT;
    case 8: return GHOSTTY_MOUSE_BUTTON_EIGHT;
    case 9: return GHOSTTY_MOUSE_BUTTON_NINE;
    default: return GHOSTTY_MOUSE_BUTTON_UNKNOWN;
    }
}

static void
report_mouse (GtkGhosttyTerminal *self, GhosttyMouseAction action, GhosttyMouseButton button,
              double x, double y, GdkModifierType state)
{
  GhosttyMouseEncoderSize size = GHOSTTY_INIT_SIZED (GhosttyMouseEncoderSize);
  bool pressed = self->buttons_down != 0;
  uint8_t buf[64];
  size_t written = 0;

  size.screen_width = self->columns * (uint32_t) self->cell_width;
  size.screen_height = self->n_rows * (uint32_t) self->cell_height;
  size.cell_width = (uint32_t) self->cell_width;
  size.cell_height = (uint32_t) self->cell_height;
  ghostty_mouse_encoder_set_from_terminal (self->mouse_encoder, self->terminal);
  ghostty_mouse_encoder_set (self->mouse_encoder, GHOSTTY_MOUSE_ENCODER_OPT_SIZE, &size);
  ghostty_mouse_encoder_set (self->mouse_encoder, GHOSTTY_MOUSE_ENCODER_OPT_ANY_BUTTON_PRESSED, &pressed);

  ghostty_mouse_event_set_action (self->mouse_event, action);
  if (button != GHOSTTY_MOUSE_BUTTON_UNKNOWN)
    ghostty_mouse_event_set_button (self->mouse_event, button);
  else
    ghostty_mouse_event_clear_button (self->mouse_event);
  ghostty_mouse_event_set_mods (self->mouse_event, mods_from_state (state));
  ghostty_mouse_event_set_position (self->mouse_event, (GhosttyMousePosition) { (float) x, (float) y });
  if (ghostty_mouse_encoder_encode (self->mouse_encoder, self->mouse_event, buf, sizeof buf, &written)
      == GHOSTTY_SUCCESS && written > 0)
    {
      viewport_cell (self, x, y, &self->report_column, &self->report_row);
      emit_input (self, buf, written);
    }
}

static void
set_selection (GtkGhosttyTerminal *self, const GhosttySelection *selection)
{
  g_clear_pointer (&self->selected_before, g_free);
  g_clear_handle_id (&self->selection_check_id, g_source_remove);
  self->gesture_selection = self->selecting && selection != NULL;
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_SELECTION, selection);
  gtk_widget_queue_draw (GTK_WIDGET (self));
  g_signal_emit (self, signals[SIGNAL_SELECTION_CHANGED], 0);
  gtk_accessible_text_update_selection_bound (GTK_ACCESSIBLE_TEXT (self));
}

/* The selected text as Ghostty copies it: soft wraps joined, trailing blanks trimmed. */
static char *format_range (GtkGhosttyTerminal *self, const GhosttySelection *selection,
                           GhosttyFormatterFormat emit, bool unwrap);

static char *
format_selection (GtkGhosttyTerminal *self, GhosttyFormatterFormat emit)
{
  GhosttySelection selection = { 0 };
  if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SELECTION, &selection) != GHOSTTY_SUCCESS)
    return NULL;
  return format_range (self, &selection, emit, true);
}

/* The text of @selection; @unwrap joins soft-wrapped lines. */
static char *
format_range (GtkGhosttyTerminal *self, const GhosttySelection *selection, GhosttyFormatterFormat emit, bool unwrap)
{
  GhosttySelection range = *selection;
  GhosttyFormatter formatter = NULL;
  bool yes = true;
  uint8_t *ptr = NULL;
  size_t len = 0;
  char *text = NULL;

  if (ghostty_formatter_terminal_new (NULL, &formatter, self->terminal) != GHOSTTY_SUCCESS)
    return NULL;
  ghostty_formatter_set (formatter, GHOSTTY_FORMATTER_OPT_EMIT, &emit);
  ghostty_formatter_set (formatter, GHOSTTY_FORMATTER_OPT_UNWRAP, &unwrap);
  ghostty_formatter_set (formatter, GHOSTTY_FORMATTER_OPT_TRIM, &yes);
  ghostty_formatter_set (formatter, GHOSTTY_FORMATTER_OPT_SELECTION, &range);
  if (ghostty_formatter_format_alloc (formatter, NULL, &ptr, &len) == GHOSTTY_SUCCESS)
    {
      text = ptr != NULL ? g_strndup ((const char *) ptr, len) : g_strdup ("");
      ghostty_free (NULL, ptr, len);
    }
  ghostty_formatter_free (formatter);
  return text;
}

static char *
selected_text (GtkGhosttyTerminal *self)
{
  return format_selection (self, GHOSTTY_FORMATTER_FORMAT_PLAIN);
}

/* A selection whose text the program changed is dropped, as in VTE: it would
 * cover, and copy, something the user never picked. Redrawing the same text
 * keeps it. */
static void
check_selection (GtkGhosttyTerminal *self)
{
  gint64 start = g_get_monotonic_time ();
  char *text;

  g_clear_handle_id (&self->selection_check_id, g_source_remove);
  if (self->selected_before == NULL || self->selecting)
    return;
  text = selected_text (self);
  if (text == NULL)
    g_clear_pointer (&self->selected_before, g_free);   /* gone, or on the other screen */
  else if (strcmp (text, self->selected_before) != 0)
    set_selection (self, NULL);
  g_free (text);
  self->selection_check_cost = g_get_monotonic_time () - start;
}

static gboolean
on_selection_check (gpointer data)
{
  GtkGhosttyTerminal *self = data;
  self->selection_check_id = 0;
  check_selection (self);
  return G_SOURCE_REMOVE;
}

/* Around each write: note the selected text before the first, look again
 * soon after. Not at every write: with a long history all selected, reading
 * it is slow, so the looks take a tenth of the time at most. */
static void
before_output (GtkGhosttyTerminal *self)
{
  self->own_word = FALSE;   /* rows can leave the history: its place is no longer sure */
  if (self->selected_before == NULL && !self->selecting)
    self->selected_before = selected_text (self);
}

static void
after_output (GtkGhosttyTerminal *self)
{
  if (self->selected_before != NULL && self->selection_check_id == 0)
    self->selection_check_id = g_timeout_add ((guint) MAX (16, self->selection_check_cost / 100),
                                              on_selection_check, self);
}

/* Plain text and, for editors that take it, HTML that keeps the colours. */
static void
copy_to (GtkGhosttyTerminal *self, GdkClipboard *clipboard)
{
  char *text = selected_text (self);
  if (text != NULL && text[0] != '\0')
    {
      char *html = format_selection (self, GHOSTTY_FORMATTER_FORMAT_HTML);
      GdkContentProvider *providers[2];
      guint n = 0;
      GBytes *bytes;
      providers[n++] = gdk_content_provider_new_typed (G_TYPE_STRING, text);
      if (html != NULL && html[0] != '\0')
        {
          bytes = g_bytes_new_take (html, strlen (html));
          html = NULL;
          providers[n++] = gdk_content_provider_new_for_bytes ("text/html", bytes);
          g_bytes_unref (bytes);
        }
      g_free (html);
      GdkContentProvider *provider = gdk_content_provider_new_union (providers, n);
      gdk_clipboard_set_content (clipboard, provider);
      g_object_unref (provider);
    }
  g_free (text);
}

/* Whether @text could run commands by itself, as Ghostty judges it: line
 * breaks, unless the program asked for pastes to be marked as such
 * (bracketed), or an attempt to end that mark early. */
static gboolean
paste_is_unsafe (GtkGhosttyTerminal *self, const char *text)
{
  GhosttyTerminalModeConfig bracketed = { ghostty_mode_new (2004, false), false };

  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_MODE, &bracketed);
  if (bracketed.value)
    return strstr (text, "\033[201~") != NULL;
  return !ghostty_paste_is_safe (text, strlen (text));
}

static void
on_clipboard_text (GObject *source, GAsyncResult *result, gpointer data)
{
  GtkGhosttyTerminal *self = data;
  char *text = gdk_clipboard_read_text_finish (GDK_CLIPBOARD (source), result, NULL);
  if (text != NULL)
    {
      gboolean handled = FALSE;
      if (paste_is_unsafe (self, text))
        g_signal_emit (self, signals[SIGNAL_UNSAFE_PASTE], 0, text, &handled);
      if (!handled)
        gtk_ghostty_terminal_paste_text (self, text);
      g_free (text);
    }
  g_object_unref (self);
}

static void
paste_from (GtkGhosttyTerminal *self, GdkClipboard *clipboard)
{
  gdk_clipboard_read_text_async (clipboard, NULL, on_clipboard_text, g_object_ref (self));
}

static GhosttySelectionGestureGeometry
gesture_geometry (GtkGhosttyTerminal *self)
{
  GhosttySelectionGestureGeometry geometry = { 0 };
  geometry.columns = self->columns;
  geometry.cell_width = (uint32_t) self->cell_width;
  geometry.padding_left = 0;
  geometry.screen_height = self->n_rows * (uint32_t) self->cell_height;
  return geometry;
}

static void stop_autoscroll (GtkGhosttyTerminal *self);

static void keep_own_word (GtkGhosttyTerminal *self, GhosttySelection *selection);

static gboolean
autoscroll_tick (gpointer data)
{
  GtkGhosttyTerminal *self = data;
  GhosttySelectionGestureGeometry geometry = gesture_geometry (self);
  GhosttySurfacePosition position = { self->pointer_x, self->pointer_y };
  GhosttyPointCoordinate cell = { 0 };
  GhosttySelection selection = { 0 };
  guint column, row;

  viewport_cell (self, self->pointer_x, self->pointer_y, &column, &row);
  cell.x = (uint16_t) column;
  cell.y = row;
  ghostty_selection_gesture_event_set (self->gesture_tick, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_VIEWPORT, &cell);
  ghostty_selection_gesture_event_set (self->gesture_tick, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_GEOMETRY, &geometry);
  ghostty_selection_gesture_event_set (self->gesture_tick, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_POSITION, &position);
  if (ghostty_selection_gesture_event (self->gesture, self->terminal, self->gesture_tick, &selection)
      != GHOSTTY_SUCCESS)
    {
      self->autoscroll_id = 0;  /* the gesture cancelled itself */
      return G_SOURCE_REMOVE;
    }
  keep_own_word (self, &selection);
  set_selection (self, &selection);
  update_adjustment (self);
  return G_SOURCE_CONTINUE;
}

static void
stop_autoscroll (GtkGhosttyTerminal *self)
{
  g_clear_handle_id (&self->autoscroll_id, g_source_remove);
}

/* While a selection is dragged out the screen stays as it is, so the text
 * under the pointer is the text that gets selected and copied, whatever the
 * program redraws (as in VTE). Output waits here, up to a limit: past it,
 * it is let through rather than fill the memory. */
#define HELD_OUTPUT_MAX (8 * 1024 * 1024)

static void
release_output (GtkGhosttyTerminal *self)
{
  GByteArray *held = g_steal_pointer (&self->held_output);

  if (held == NULL)
    return;
  gtk_ghostty_terminal_feed_data (self, held->data, held->len);
  g_byte_array_unref (held);
}

static void
hold_output (GtkGhosttyTerminal *self)
{
  if (self->held_output == NULL)
    self->held_output = g_byte_array_new ();
}

static void
end_selecting (GtkGhosttyTerminal *self)
{
  self->selecting = FALSE;
  stop_autoscroll (self);
}

/* A press outside the menu closes it. GTK does that itself only until a
 * submenu has been open: the submenu takes over the grab that tells GTK of
 * such presses, and takes it along when it closes. The presses then come
 * here, as the menu is still what GTK sends all input to. */
static gboolean
on_menu_event (GtkEventControllerLegacy *controller, GdkEvent *event, gpointer data)
{
  GtkWidget *menu = gtk_event_controller_get_widget (GTK_EVENT_CONTROLLER (controller));
  GdkEventType type = gdk_event_get_event_type (event);
  GdkSurface *surface = gdk_event_get_surface (event);
  GtkNative *native;

  if ((type != GDK_BUTTON_PRESS && type != GDK_TOUCH_BEGIN) || surface == NULL)
    return GDK_EVENT_PROPAGATE;
  native = gtk_native_get_for_surface (surface);
  if (native != NULL && (GTK_WIDGET (native) == menu || gtk_widget_is_ancestor (GTK_WIDGET (native), menu)))
    return GDK_EVENT_PROPAGATE;   /* in the menu, or a submenu */
  gtk_popover_popdown (GTK_POPOVER (menu));
  return GDK_EVENT_STOP;
}

/* The context menu at (x, y), after the host has had its say. */
static gboolean
popup_context_menu (GtkGhosttyTerminal *self, double x, double y)
{
  GdkRectangle where = { (int) x, (int) y, 1, 1 };

  if (self->context_menu_model == NULL)
    return FALSE;
  g_signal_emit (self, signals[SIGNAL_SETUP_CONTEXT_MENU], 0, x, y);
  if (self->context_menu == NULL)
    {
      GtkEventController *outside = gtk_event_controller_legacy_new ();
      /* Submenus open beside it, as in Ghostty, not in its place. */
      self->context_menu = gtk_popover_menu_new_from_model_full (self->context_menu_model, GTK_POPOVER_MENU_NESTED);
      gtk_widget_set_parent (self->context_menu, GTK_WIDGET (self));
      gtk_popover_set_has_arrow (GTK_POPOVER (self->context_menu), FALSE);
      gtk_widget_set_halign (self->context_menu, GTK_ALIGN_START);
      gtk_event_controller_set_propagation_phase (outside, GTK_PHASE_CAPTURE);
      g_signal_connect (outside, "event", G_CALLBACK (on_menu_event), NULL);
      gtk_widget_add_controller (self->context_menu, outside);
    }
  gtk_popover_set_pointing_to (GTK_POPOVER (self->context_menu), &where);
  gtk_popover_popup (GTK_POPOVER (self->context_menu));
  return TRUE;
}

/* Control and Alt (macOS: Option) held while dragging select a rectangle, as in Ghostty. */
static void
set_rectangle (GhosttySelectionGestureEvent event, GdkModifierType state)
{
#ifdef __APPLE__
  bool rectangle = (state & GDK_ALT_MASK) != 0;
#else
  bool rectangle = (state & (GDK_CONTROL_MASK | GDK_SUPER_MASK)) != 0 && (state & GDK_ALT_MASK) != 0;
#endif
  ghostty_selection_gesture_event_set (event, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_RECTANGLE, &rectangle);
}

static gboolean
is_before (GhosttyPointCoordinate a, GhosttyPointCoordinate b)
{
  return a.y < b.y || (a.y == b.y && a.x < b.x);
}

static gboolean
screen_ref (GtkGhosttyTerminal *self, GhosttyPointCoordinate where, GhosttyGridRef *ref)
{
  GhosttyPoint point = { GHOSTTY_POINT_TAG_SCREEN };
  point.value.coordinate = where;
  return ghostty_terminal_grid_ref (self->terminal, point, ref) == GHOSTTY_SUCCESS;
}

/* The word the application chose stays whole while words are added to it. */
static void
keep_own_word (GtkGhosttyTerminal *self, GhosttySelection *selection)
{
  GhosttyPointCoordinate start = { 0 }, end = { 0 };

  if (!self->own_word || selection->rectangle
      || ghostty_terminal_point_from_grid_ref (self->terminal, &selection->start, GHOSTTY_POINT_TAG_SCREEN, &start)
           != GHOSTTY_SUCCESS
      || ghostty_terminal_point_from_grid_ref (self->terminal, &selection->end, GHOSTTY_POINT_TAG_SCREEN, &end)
           != GHOSTTY_SUCCESS)
    return;
  if (is_before (self->word_start, start))
    screen_ref (self, self->word_start, &selection->start);
  if (is_before (end, self->word_end))
    screen_ref (self, self->word_end, &selection->end);
}

static void
drag_selection (GtkGhosttyTerminal *self, double x, double y, GdkModifierType state)
{
  GhosttyGridRef ref;
  GhosttySurfacePosition position = { x, y };
  GhosttySelectionGestureGeometry geometry = gesture_geometry (self);
  GhosttySelection selection = { 0 };
  GhosttySelectionGestureAutoscroll autoscroll = GHOSTTY_SELECTION_GESTURE_AUTOSCROLL_NONE;

  if (!viewport_ref (self, x, y, &ref))
    return;
  ghostty_selection_gesture_event_set (self->gesture_drag, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_REF, &ref);
  ghostty_selection_gesture_event_set (self->gesture_drag, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_POSITION, &position);
  ghostty_selection_gesture_event_set (self->gesture_drag, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_GEOMETRY, &geometry);
  set_rectangle (self->gesture_drag, state);
  set_rectangle (self->gesture_tick, state);   /* scrolling on by itself, as last dragged */
  if (ghostty_selection_gesture_event (self->gesture, self->terminal, self->gesture_drag, &selection)
      == GHOSTTY_SUCCESS)
    {
      keep_own_word (self, &selection);
      set_selection (self, &selection);
    }
  ghostty_selection_gesture_get (self->gesture, self->terminal, GHOSTTY_SELECTION_GESTURE_DATA_AUTOSCROLL,
                                 &autoscroll);
  if (autoscroll != GHOSTTY_SELECTION_GESTURE_AUTOSCROLL_NONE && self->autoscroll_id == 0)
    self->autoscroll_id = g_timeout_add (15, autoscroll_tick, self);
  else if (autoscroll == GHOSTTY_SELECTION_GESTURE_AUTOSCROLL_NONE)
    stop_autoscroll (self);
}

static gboolean
has_selection (GtkGhosttyTerminal *self)
{
  GhosttySelection selection = { 0 };
  return ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SELECTION, &selection) == GHOSTTY_SUCCESS;
}

static void
on_pressed (GtkGestureClick *click, int n_press, double x, double y, GtkGhosttyTerminal *self)
{
  GdkEvent *event = gtk_event_controller_get_current_event (GTK_EVENT_CONTROLLER (click));
  GdkModifierType state = gtk_event_controller_get_current_event_state (GTK_EVENT_CONTROLLER (click));
  guint button = gtk_gesture_single_get_current_button (GTK_GESTURE_SINGLE (click));
  double widget_x = x, widget_y = y;   /* for the menu, which points in widget coordinates */

  to_grid (self, &x, &y);
  gtk_widget_grab_focus (GTK_WIDGET (self));
  self->pointer_x = x;
  self->pointer_y = y;

  if (reporting_mouse (self, state))
    {
      GhosttyMouseButton ghostty_button = mouse_button (button);
      if (ghostty_button != GHOSTTY_MOUSE_BUTTON_UNKNOWN)
        {
          self->buttons_down |= 1u << button;
          report_mouse (self, GHOSTTY_MOUSE_ACTION_PRESS, ghostty_button, x, y, state);
        }
      return;
    }

  if (button == GDK_BUTTON_SECONDARY && self->right_click_paste && !(state & GDK_SHIFT_MASK))
    {
      gtk_gesture_set_state (GTK_GESTURE (click), GTK_EVENT_SEQUENCE_CLAIMED);
      paste_from (self, gtk_widget_get_clipboard (GTK_WIDGET (self)));
      return;
    }

  /* Secondary click: the host's menu (programs that want the mouse get the
   * click instead, unless Shift is held; see reporting_mouse()). */
  if (button == GDK_BUTTON_SECONDARY && popup_context_menu (self, widget_x, widget_y))
    {
      gtk_gesture_set_state (GTK_GESTURE (click), GTK_EVENT_SEQUENCE_CLAIMED);
      return;
    }

  if (button == GDK_BUTTON_PRIMARY)
    {
      GhosttyGridRef ref;
      GhosttySurfacePosition position = { x, y };
      uint64_t time_ns = event != NULL ? (uint64_t) gdk_event_get_time (event) * 1000000u : 0;
      GhosttySelection selection = { 0 };
      if (!viewport_ref (self, x, y, &ref))
        return;
      if ((state & GDK_SHIFT_MASK) && self->gesture_selection && has_selection (self))
        {
          /* On from where the selection was begun, by words or lines if it
           * was: as if the button had never been let go. */
          self->selecting = TRUE;
          hold_output (self);
          drag_selection (self, x, y, state);
          return;
        }
      ghostty_selection_gesture_event_set (self->gesture_press, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_REF, &ref);
      ghostty_selection_gesture_event_set (self->gesture_press, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_POSITION, &position);
      if (time_ns != 0)
        {
          /* Repeat clicks (word, line) follow the desktop's double-click
           * settings; libghostty has no defaults for them. */
          GtkSettings *settings = gtk_widget_get_settings (GTK_WIDGET (self));
          int interval_ms = 400, distance = 5;
          uint64_t interval_ns;
          double max_distance;
          g_object_get (settings, "gtk-double-click-time", &interval_ms,
                        "gtk-double-click-distance", &distance, NULL);
          interval_ns = (uint64_t) MAX (1, interval_ms) * 1000000u;
          max_distance = MAX (1, distance);
          ghostty_selection_gesture_event_set (self->gesture_press, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_TIME_NS, &time_ns);
          ghostty_selection_gesture_event_set (self->gesture_press,
                                               GHOSTTY_SELECTION_GESTURE_EVENT_OPT_REPEAT_INTERVAL_NS, &interval_ns);
          ghostty_selection_gesture_event_set (self->gesture_press,
                                               GHOSTTY_SELECTION_GESTURE_EVENT_OPT_REPEAT_DISTANCE, &max_distance);
        }
      {
        /* Three clicks select the line, or with Control a command's output
         * (shell integration), as in Ghostty. */
        GhosttySelectionGestureBehaviors behaviors = {
          GHOSTTY_SELECTION_GESTURE_BEHAVIOR_CELL, GHOSTTY_SELECTION_GESTURE_BEHAVIOR_WORD,
          mods_from_state (state) & (GHOSTTY_MODS_CTRL | GHOSTTY_MODS_SUPER)
            ? GHOSTTY_SELECTION_GESTURE_BEHAVIOR_OUTPUT : GHOSTTY_SELECTION_GESTURE_BEHAVIOR_LINE,
        };
        ghostty_selection_gesture_event_set (self->gesture_press, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_BEHAVIORS, &behaviors);
      }
      self->selecting = TRUE;
      hold_output (self);
      /* A single press only anchors; double and triple clicks select word and line. */
      if (ghostty_selection_gesture_event (self->gesture, self->terminal, self->gesture_press, &selection)
          == GHOSTTY_SUCCESS)
        {
          GhosttySelectionGestureBehavior behavior = GHOSTTY_SELECTION_GESTURE_BEHAVIOR_CELL;
          gboolean handled = FALSE;
          self->own_word = FALSE;
          ghostty_selection_gesture_get (self->gesture, self->terminal, GHOSTTY_SELECTION_GESTURE_DATA_BEHAVIOR, &behavior);
          if (behavior == GHOSTTY_SELECTION_GESTURE_BEHAVIOR_WORD)
            g_signal_emit (self, signals[SIGNAL_SELECT_WORD], 0, widget_x, widget_y, &handled);
          if (!handled)
            set_selection (self, &selection);
          else if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SELECTION, &selection) == GHOSTTY_SUCCESS)
            self->own_word = ghostty_terminal_point_from_grid_ref (self->terminal, &selection.start,
                                                                   GHOSTTY_POINT_TAG_SCREEN, &self->word_start) == GHOSTTY_SUCCESS
                             && ghostty_terminal_point_from_grid_ref (self->terminal, &selection.end,
                                                                      GHOSTTY_POINT_TAG_SCREEN, &self->word_end) == GHOSTTY_SUCCESS;
        }
      else
        {
          self->own_word = FALSE;
          set_selection (self, NULL);
        }
    }
  else if (button == GDK_BUTTON_MIDDLE)
    paste_from (self, gtk_widget_get_primary_clipboard (GTK_WIDGET (self)));
}

static void
on_released (GtkGestureClick *click, int n_press, double x, double y, GtkGhosttyTerminal *self)
{
  GdkModifierType state = gtk_event_controller_get_current_event_state (GTK_EVENT_CONTROLLER (click));
  guint button = gtk_gesture_single_get_current_button (GTK_GESTURE_SINGLE (click));

  to_grid (self, &x, &y);
  if (self->buttons_down & (1u << button))
    {
      self->buttons_down &= ~(1u << button);
      report_mouse (self, GHOSTTY_MOUSE_ACTION_RELEASE, mouse_button (button), x, y, state);
      return;
    }
  if (button == GDK_BUTTON_PRIMARY && self->selecting)
    {
      GhosttyGridRef ref;
      end_selecting (self);
      if (viewport_ref (self, x, y, &ref))
        ghostty_selection_gesture_event_set (self->gesture_release, GHOSTTY_SELECTION_GESTURE_EVENT_OPT_REF, &ref);
      ghostty_selection_gesture_event (self->gesture, self->terminal, self->gesture_release, NULL);
      copy_to (self, gtk_widget_get_primary_clipboard (GTK_WIDGET (self)));
      if (self->copy_on_select)
        copy_to (self, gtk_widget_get_clipboard (GTK_WIDGET (self)));
      release_output (self);   /* only now: it may change what is selected */
    }
}

/* The press ended without a release (another gesture took it, the window
 * went away): the terminal must not stay held. */
static void
on_click_cancel (GtkGesture *click, GdkEventSequence *sequence, GtkGhosttyTerminal *self)
{
  if (!self->selecting)
    return;
  end_selecting (self);
  ghostty_selection_gesture_event (self->gesture, self->terminal, self->gesture_release, NULL);
  release_output (self);
}

static void
on_motion (GtkEventControllerMotion *motion, double x, double y, GtkGhosttyTerminal *self)
{
  GdkModifierType state = gtk_event_controller_get_current_event_state (GTK_EVENT_CONTROLLER (motion));
  to_grid (self, &x, &y);
  self->pointer_x = x;
  self->pointer_y = y;

  if (self->selecting)
    {
      drag_selection (self, x, y, state);
      return;
    }
  /* Motion reports: the encoder drops what the program's tracking mode does not want. */
  if (reporting_mouse (self, state))
    {
      GhosttyMouseButton held = GHOSTTY_MOUSE_BUTTON_UNKNOWN;
      guint column, row;
      /* Once per cell, unless the program counts in pixels (1016). The
       * encoder can do this too, but libghostty-vt 1.0.0 forgets the cell
       * each time it is told the terminal's modes. */
      viewport_cell (self, x, y, &column, &row);
      if (column == self->report_column && row == self->report_row
          && !mode_enabled (self, ghostty_mode_new (1016, false)))
        return;
      for (guint b = 1; b <= 9 && held == GHOSTTY_MOUSE_BUTTON_UNKNOWN; b++)
        if (self->buttons_down & (1u << b))
          held = mouse_button (b);
      report_mouse (self, GHOSTTY_MOUSE_ACTION_MOTION, held, x, y, state);
    }
  else
    self->report_column = self->report_row = G_MAXUINT;   /* the next program hears of this cell again */
}

static void
send_key (GtkGhosttyTerminal *self, GhosttyKey key)
{
  GhosttyKeyEvent event = NULL;
  uint8_t buf[16];
  size_t written = 0;
  if (ghostty_key_event_new (NULL, &event) != GHOSTTY_SUCCESS)
    return;
  ghostty_key_event_set_action (event, GHOSTTY_KEY_ACTION_PRESS);
  ghostty_key_event_set_key (event, key);
  ghostty_key_encoder_set_from_terminal (self->key_encoder, self->terminal);
  if (self->legacy_keyboard)
    {
      GhosttyKittyKeyFlags flags = GHOSTTY_KITTY_KEY_DISABLED;
      ghostty_key_encoder_set (self->key_encoder, GHOSTTY_KEY_ENCODER_OPT_KITTY_FLAGS, &flags);
    }
  if (ghostty_key_encoder_encode (self->key_encoder, event, buf, sizeof buf, &written) == GHOSTTY_SUCCESS)
    emit_input (self, buf, written);
  ghostty_key_event_free (event);
}

static gboolean
on_scroll (GtkEventControllerScroll *controller, double dx, double dy, GtkGhosttyTerminal *self)
{
  GdkModifierType state = gtk_event_controller_get_current_event_state (GTK_EVENT_CONTROLLER (controller));
  GdkScrollUnit unit = gtk_event_controller_scroll_get_unit (controller);
  double rows = unit == GDK_SCROLL_UNIT_WHEEL ? dy * self->wheel_lines
                                                 : dy * self->touchpad_speed / MAX (1, self->cell_height);
  double columns = unit == GDK_SCROLL_UNIT_WHEEL ? dx : dx / MAX (1, self->cell_width);
  int steps;

  if (reporting_mouse (self, state) != self->wheel_reported)
    {
      /* A part of a step scrolled here is not the program's, nor the other way. */
      self->wheel_reported = !self->wheel_reported;
      self->scroll_remainder = self->scroll_remainder_x = 0;
    }

  /* Sideways there is nothing to scroll here, but programs with the mouse are told. */
  if (dx != 0 && reporting_mouse (self, state))
    {
      GhosttyMouseButton wheel = dx < 0 ? GHOSTTY_MOUSE_BUTTON_SIX : GHOSTTY_MOUSE_BUTTON_SEVEN;
      self->scroll_remainder_x += columns;
      steps = (int) self->scroll_remainder_x;
      self->scroll_remainder_x -= steps;
      for (int i = 0; i < ABS (steps); i++)
        report_mouse (self, GHOSTTY_MOUSE_ACTION_PRESS, wheel, self->pointer_x, self->pointer_y, state);
    }
  else if (dx != 0 && dy == 0)
    return GDK_EVENT_PROPAGATE;

  self->scroll_remainder += rows;
  steps = (int) self->scroll_remainder;
  if (steps == 0)
    return GDK_EVENT_STOP;
  self->scroll_remainder -= steps;

  if (reporting_mouse (self, state))
    {
      GhosttyMouseButton wheel = steps < 0 ? GHOSTTY_MOUSE_BUTTON_FOUR : GHOSTTY_MOUSE_BUTTON_FIVE;
      for (int i = 0; i < ABS (steps); i++)
        report_mouse (self, GHOSTTY_MOUSE_ACTION_PRESS, wheel, self->pointer_x, self->pointer_y, state);
      return GDK_EVENT_STOP;
    }
  if (mode_enabled (self, GHOSTTY_MODE_ALT_SCREEN_SAVE_CURSOR_CLEAR_ENTER)
      || mode_enabled (self, GHOSTTY_MODE_ALT_SCREEN) || mode_enabled (self, GHOSTTY_MODE_ALT_SCREEN_LEGACY))
    {
      /* No history on the alternate screen: with mode 1007 the wheel becomes
       * arrow keys for the pager or editor. */
      if (mode_enabled (self, GHOSTTY_MODE_MOUSE_ALTERNATE_SCROLL))
        for (int i = 0; i < ABS (steps); i++)
          send_key (self, steps < 0 ? GHOSTTY_KEY_ARROW_UP : GHOSTTY_KEY_ARROW_DOWN);
      return GDK_EVENT_STOP;
    }
  {
    GhosttyTerminalScrollViewport behavior = { GHOSTTY_TERMINAL_SCROLL_VIEWPORT_DELTA };
    behavior.value.delta = steps;
    scroll_viewport (self, behavior);
  }

  return GDK_EVENT_STOP;
}

/* ------------------------------------------------------------ public API */

/**
 * gtk_ghostty_terminal_new:
 *
 * Creates an empty terminal of 80 columns and 24 rows. Connect [signal@GtkGhostty.Terminal::input] and
 * [signal@GtkGhostty.Terminal::reply] to what runs in it, or use [method@GtkGhostty.Pty.attach].
 *
 * Returns: (transfer floating): a new terminal view
 */
GtkWidget *
gtk_ghostty_terminal_new (void)
{
  return g_object_new (GTK_GHOSTTY_TYPE_TERMINAL, NULL);
}

/**
 * gtk_ghostty_terminal_feed_data:
 * @self: the terminal
 * @data: (array length=length): bytes the program wrote
 * @length: number of bytes
 *
 * Feeds program output into the terminal. Replies the terminal generates
 * are emitted as [signal@GtkGhostty.Terminal::reply] after the bytes are processed.
 * While the user drags out a selection the bytes wait, and are processed
 * when the mouse button is let go.
 */
void
gtk_ghostty_terminal_feed_data (GtkGhosttyTerminal *self, const guint8 *data, gsize length)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  if (length == 0)
    return;
  if (self->held_output != NULL)
    {
      g_byte_array_append (self->held_output, data, (guint) length);
      if (self->held_output->len > HELD_OUTPUT_MAX)
        release_output (self);
      return;
    }
  before_output (self);
  if (self->decoder != (GIConv) -1)
    {
      GByteArray *utf8 = decode_output (self, data, length);
      ghostty_terminal_vt_write (self->terminal, utf8->data, utf8->len);
      g_byte_array_unref (utf8);
    }
  else
    ghostty_terminal_vt_write (self->terminal, data, length);
  after_output (self);
  if (self->scroll_on_output)
    scroll_to_bottom (self);
  apply_pending_cursor_reset (self);
  if (self->blink_source != 0 || self->blink_off)
    restart_blink (self);
  flush_effects (self);
  update_adjustment (self);
  gtk_widget_queue_draw (GTK_WIDGET (self));
  g_signal_emit (self, signals[SIGNAL_CONTENTS_CHANGED], 0);
}

/**
 * gtk_ghostty_terminal_feed:
 * @self: the terminal
 * @data: bytes the program wrote
 *
 * Shows output from the program: text and escape sequences, in pieces of any
 * size. A sequence may be split anywhere.
 */
void
gtk_ghostty_terminal_feed (GtkGhosttyTerminal *self, GBytes *data)
{
  gsize length = 0;
  const guint8 *bytes;
  g_return_if_fail (data != NULL);
  bytes = g_bytes_get_data (data, &length);
  gtk_ghostty_terminal_feed_data (self, bytes, length);
}

/**
 * gtk_ghostty_terminal_paste_text:
 * @self: the terminal
 * @text: UTF-8 text to paste
 *
 * Emits `text` as input, with control bytes replaced and framed for
 * bracketed paste when the program asked for it. Whether to confirm an
 * unsafe paste first (see [func@GtkGhostty.Terminal.paste_is_safe]) is up to
 * the caller.
 */
void
gtk_ghostty_terminal_paste_text (GtkGhosttyTerminal *self, const char *text)
{
  GhosttyTerminalModeConfig mode = { ghostty_mode_new (2004, false), false };
  char *copy;
  uint8_t *buf;
  size_t length, needed = 0;

  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  g_return_if_fail (text != NULL);
  length = strlen (text);
  if (length == 0)
    return;
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_MODE, &mode);
  copy = g_memdup2 (text, length);  /* encoded in place */
  if (ghostty_paste_encode (copy, length, mode.value, NULL, 0, &needed) != GHOSTTY_OUT_OF_SPACE)
    {
      g_free (copy);
      return;
    }
  buf = g_malloc (needed);
  if (ghostty_paste_encode (copy, length, mode.value, buf, needed, &needed) == GHOSTTY_SUCCESS)
    {
      scroll_to_bottom (self);
      emit_input (self, buf, needed);
    }
  g_free (buf);
  g_free (copy);
}

/**
 * gtk_ghostty_terminal_paste_is_safe:
 * @text: UTF-8 text
 *
 * Whether pasting `text` could not run a command by itself. It looks at the text
 * alone; [signal@GtkGhostty.Terminal::unsafe-paste] also knows whether the program asked
 * for pastes to be marked.
 *
 * Returns: `FALSE` when `text` could run commands on its own (newlines,
 *   or an attempt to end bracketed paste early)
 */
gboolean
gtk_ghostty_terminal_paste_is_safe (const char *text)
{
  g_return_val_if_fail (text != NULL, TRUE);
  return ghostty_paste_is_safe (text, strlen (text));
}

/* --------------------------------------------------------- appearance */

static GhosttyColorRgb
to_rgb (const GdkRGBA *color)
{
  return (GhosttyColorRgb) { (uint8_t) CLAMP (color->red * 255 + 0.5, 0, 255),
                             (uint8_t) CLAMP (color->green * 255 + 0.5, 0, 255),
                             (uint8_t) CLAMP (color->blue * 255 + 0.5, 0, 255) };
}

/**
 * gtk_ghostty_terminal_set_colors:
 * @self: the terminal
 * @foreground: (nullable): default text colour, or `NULL` for the built-in one
 * @background: (nullable): default background, or `NULL` for the built-in one
 * @cursor: (nullable): cursor colour, or `NULL` to follow the text
 * @palette: (array length=palette_size) (nullable): the first palette
 *   entries (16 for a usual theme); the rest keep their defaults
 * @palette_size: number of palette entries, at most 256
 *
 * Sets the theme. These are defaults: programs can still change colours
 * with OSC sequences, as in other terminals.
 */
void
gtk_ghostty_terminal_set_colors (GtkGhosttyTerminal *self, const GdkRGBA *foreground, const GdkRGBA *background,
                                 const GdkRGBA *cursor, const GdkRGBA *palette, gsize palette_size)
{
  GhosttyColorRgb fg, bg, cur, colors[256];
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  /* Never leave the defaults unset: colour queries (OSC 10/11), which vim
   * and others use to pick a light or dark look, go unanswered without. */
  fg = foreground != NULL ? to_rgb (foreground) : self->builtin_fg;
  bg = background != NULL ? to_rgb (background) : self->builtin_bg;
  if (cursor != NULL)
    cur = to_rgb (cursor);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_FOREGROUND, &fg);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_BACKGROUND, &bg);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_CURSOR, cursor != NULL ? &cur : NULL);
  if (palette != NULL && palette_size > 0)
    {
      /* Start from the built-in palette, so a 16-colour theme keeps the
       * 256-colour cube and greys. */
      ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_PALETTE, NULL);
      ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_COLOR_PALETTE_DEFAULT, colors);
      for (gsize i = 0; i < MIN (palette_size, 256); i++)
        colors[i] = to_rgb (&palette[i]);
      ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_PALETTE, colors);
    }
  else
    ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_PALETTE, NULL);
  g_ptr_array_set_size (self->row_cache, 0);  /* resolved colours are cached per row */
  gtk_widget_queue_draw (GTK_WIDGET (self));
  {
    /* Programs that asked (mode 2031) are told when it turns dark or light. */
    gboolean dark = ghostty_color_perceived_luminance (&bg) < 0.5;
    if (dark != self->dark && mode_enabled (self, ghostty_mode_new (2031, false)))
      {
        GBytes *reply = g_bytes_new_static (dark ? "\033[?997;1n" : "\033[?997;2n", 9);
        g_signal_emit (self, signals[SIGNAL_REPLY], 0, reply);
        g_bytes_unref (reply);
      }
    self->dark = dark;
  }
}

/* Whether the parser is between sequences (and not inside a UTF-8
 * character), so bytes of our own cannot split one of the program's. */
static gboolean
parser_at_ground (GtkGhosttyTerminal *self)
{
  GhosttyTerminalWriteStop stop = GHOSTTY_INIT_SIZED (GhosttyTerminalWriteStop);
  return ghostty_terminal_vt_write_until (self->terminal, NULL, 0, GHOSTTY_TERMINAL_BOUNDARY_GROUND, &stop)
         == GHOSTTY_SUCCESS;
}

static void
apply_pending_cursor_reset (GtkGhosttyTerminal *self)
{
  if (!self->cursor_reset_pending || !parser_at_ground (self))
    return;
  self->cursor_reset_pending = FALSE;
  ghostty_terminal_vt_write (self->terminal, (const uint8_t *) "\x1b[0 q", 5);
  flush_effects (self);
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

static void
apply_cursor_style (GtkGhosttyTerminal *self)
{
  GhosttyCursorStyle style = self->cursor_shape == GTK_GHOSTTY_CURSOR_SHAPE_IBEAM ? GHOSTTY_CURSOR_STYLE_BAR
                             : self->cursor_shape == GTK_GHOSTTY_CURSOR_SHAPE_UNDERLINE ? GHOSTTY_CURSOR_STYLE_UNDERLINE
                             : GHOSTTY_CURSOR_STYLE_BLOCK;
  bool blink = self->cursor_blink;
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_DEFAULT_CURSOR_STYLE, &style);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_DEFAULT_CURSOR_BLINK, &blink);
  /* The defaults apply on a cursor-style reset (DECSCUSR 0). Doing one now
   * would land inside a sequence the program has only partly sent, so it
   * waits for the parser to be between sequences. */
  self->cursor_reset_pending = TRUE;
  apply_pending_cursor_reset (self);
}

/**
 * gtk_ghostty_terminal_set_cursor_shape:
 * @self: the terminal
 * @shape: the default cursor shape
 *
 * Sets the shape the cursor has unless the program chooses another
 * (DECSCUSR). Applied as soon as the program is between escape sequences.
 */
void
gtk_ghostty_terminal_set_cursor_shape (GtkGhosttyTerminal *self, GtkGhosttyCursorShape shape)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  self->cursor_shape = shape;
  apply_cursor_style (self);
}

/**
 * gtk_ghostty_terminal_get_cursor_shape:
 * @self: the terminal
 *
 * The default shape set with [method@GtkGhostty.Terminal.set_cursor_shape], not what
 * a program changed it to.
 *
 * Returns: the default cursor shape set with
 *   [method@GtkGhostty.Terminal.set_cursor_shape]
 */
GtkGhosttyCursorShape
gtk_ghostty_terminal_get_cursor_shape (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), GTK_GHOSTTY_CURSOR_SHAPE_BLOCK);
  return self->cursor_shape;
}

/**
 * gtk_ghostty_terminal_set_cursor_blink:
 * @self: the terminal
 * @blink: whether the cursor blinks by default
 *
 * The default, which programs can override (DECSCUSR, mode 12). The cursor
 * blinks only while the terminal has the focus, and follows GTK's
 * gtk-cursor-blink, gtk-cursor-blink-time and gtk-cursor-blink-timeout
 * settings.
 */
void
gtk_ghostty_terminal_set_cursor_blink (GtkGhosttyTerminal *self, gboolean blink)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  self->cursor_blink = !!blink;
  apply_cursor_style (self);
}

/**
 * gtk_ghostty_terminal_set_scrollback_lines:
 * @self: the terminal
 * @lines: rows of history to keep (approximately: whole pages are pruned)
 *
 * Sets how much history is kept; 0 keeps none.
 */
void
gtk_ghostty_terminal_set_scrollback_lines (GtkGhosttyTerminal *self, guint lines)
{
  size_t max_lines = lines, max_bytes = lines > 0 ? SIZE_MAX : 0;
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_SCROLLBACK_MAX_BYTES, &max_bytes);
  if (lines > 0)
    ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_SCROLLBACK_MAX_LINES, &max_lines);
  update_adjustment (self);
}

/**
 * gtk_ghostty_terminal_set_font_scale:
 * @self: the terminal
 * @scale: zoom factor applied to the font size (1.0 is the font's own)
 *
 * Zooms the text without changing the font set with
 * [method@GtkGhostty.Terminal.set_font_desc].
 */
void
gtk_ghostty_terminal_set_font_scale (GtkGhosttyTerminal *self, double scale)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  scale = CLAMP (scale, 0.25, 4.0);
  if (scale == self->font_scale)
    return;
  self->font_scale = scale;
  self->metrics_valid = FALSE;
  gtk_widget_queue_resize (GTK_WIDGET (self));
}

/**
 * gtk_ghostty_terminal_get_font_scale:
 * @self: the terminal
 *
 * The zoom factor set with [method@GtkGhostty.Terminal.set_font_scale].
 *
 * Returns: the zoom factor set with [method@GtkGhostty.Terminal.set_font_scale]
 */
double
gtk_ghostty_terminal_get_font_scale (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), 1.0);
  return self->font_scale;
}

/* ------------------------------------------------------------- search */

/* The whole screen (history included) as plain text, one line per row. */
static char **
screen_lines (GtkGhosttyTerminal *self)
{
  GhosttyFormatter formatter = NULL;
  bool no = false;
  uint8_t *ptr = NULL;
  size_t len = 0;
  char *text, **lines;
  if (ghostty_formatter_terminal_new (NULL, &formatter, self->terminal) != GHOSTTY_SUCCESS)
    return g_new0 (char *, 1);
  ghostty_formatter_set (formatter, GHOSTTY_FORMATTER_OPT_UNWRAP, &no);
  ghostty_formatter_set (formatter, GHOSTTY_FORMATTER_OPT_TRIM, &no);
  ghostty_formatter_format_alloc (formatter, NULL, &ptr, &len);
  text = ptr != NULL ? g_strndup ((const char *) ptr, len) : g_strdup ("");
  ghostty_free (NULL, ptr, len);
  ghostty_formatter_free (formatter);
  lines = g_strsplit (text, "\n", -1);
  g_free (text);
  return lines;
}

/* Cell column of byte offset @offset in @line, by the terminal's widths. */
static int
column_of (const char *line, int offset)
{
  glong n = 0;
  gunichar *cps = g_utf8_to_ucs4_fast (line, offset, &n);
  int column = 0;
  for (glong i = 0; i < n;)
    {
      uint8_t width = 1;
      size_t count = ghostty_unicode_grapheme_width ((const uint32_t *) cps + i, (size_t) (n - i), &width);
      column += width;
      i += count > 0 ? (glong) count : 1;
    }
  g_free (cps);
  return column;
}

/**
 * gtk_ghostty_terminal_search_set_pattern:
 * @self: the terminal
 * @pattern: (nullable): text to find, or `NULL` to end the search
 * @regex: whether `pattern` is a regular expression (PCRE)
 * @case_sensitive: whether case must match
 *
 * Starts a search; [method@GtkGhostty.Terminal.search_find] then goes from hit to hit.
 *
 * Returns: `FALSE` when `pattern` is not a valid regular expression (it is
 *   then searched as plain text)
 */
gboolean
gtk_ghostty_terminal_search_set_pattern (GtkGhosttyTerminal *self, const char *pattern, gboolean regex,
                                         gboolean case_sensitive)
{
  GRegexCompileFlags flags = G_REGEX_OPTIMIZE | (case_sensitive ? 0 : G_REGEX_CASELESS);
  gboolean valid = TRUE;
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  g_clear_pointer (&self->search, g_regex_unref);
  self->search_row = self->search_column = -1;
  if (self->plain_search != NULL)
    ghostty_search_set (self->plain_search, GHOSTTY_SEARCH_OPT_NEEDLE, NULL);
  if (pattern == NULL || pattern[0] == '\0')
    return TRUE;
  if (!regex && !case_sensitive)
    {
      /* The common find bar: libghostty's own search, which follows
       * history, the alternate screen and new output incrementally. Its
       * matching ignores ASCII case only. */
      GhosttyString needle = { (const uint8_t *) pattern, strlen (pattern) };
      if (self->plain_search != NULL
          || ghostty_search_new (NULL, &self->plain_search, self->terminal) == GHOSTTY_SUCCESS)
        {
          ghostty_search_set (self->plain_search, GHOSTTY_SEARCH_OPT_NEEDLE, &needle);
          return TRUE;
        }
    }
  if (regex)
    self->search = g_regex_new (pattern, flags, 0, NULL);
  if (self->search == NULL)
    {
      char *escaped = g_regex_escape_string (pattern, -1);
      valid = !regex;
      self->search = g_regex_new (escaped, flags, 0, NULL);
      g_free (escaped);
    }
  return valid;
}

static gboolean
select_hit (GtkGhosttyTerminal *self, int row, int start_column, int end_column)
{
  GhosttyPoint start = { GHOSTTY_POINT_TAG_SCREEN }, end = { GHOSTTY_POINT_TAG_SCREEN };
  GhosttySelection selection = { 0 };
  GhosttyTerminalScrollbar bar = { 0 };
  start.value.coordinate.x = (uint16_t) MIN (start_column, (int) self->columns - 1);
  start.value.coordinate.y = (uint32_t) row;
  end.value.coordinate.x = (uint16_t) MIN (MAX (start_column, end_column - 1), (int) self->columns - 1);
  end.value.coordinate.y = (uint32_t) row;
  if (ghostty_terminal_grid_ref (self->terminal, start, &selection.start) != GHOSTTY_SUCCESS
      || ghostty_terminal_grid_ref (self->terminal, end, &selection.end) != GHOSTTY_SUCCESS)
    return FALSE;
  set_selection (self, &selection);
  /* Bring the row into view, centred, unless it already is. */
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar);
  if ((uint64_t) row < bar.offset || (uint64_t) row >= bar.offset + bar.len)
    {
      GhosttyTerminalScrollViewport behavior = { GHOSTTY_TERMINAL_SCROLL_VIEWPORT_ROW };
      behavior.value.row = (size_t) MAX (0, row - (int) self->n_rows / 2);
      scroll_viewport (self, behavior);
    }
  return TRUE;
}

/**
 * gtk_ghostty_terminal_search_find:
 * @self: the terminal
 * @backwards: search towards older output
 *
 * Finds the next hit after (or before) the previous one, wrapping around,
 * selects it and scrolls it into view.
 *
 * Returns: whether something was found
 */
gboolean
gtk_ghostty_terminal_search_find (GtkGhosttyTerminal *self, gboolean backwards)
{
  char **lines;
  int n, start_row, found_row = -1, found_start = 0, found_end = 0;
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  if (self->search == NULL && self->plain_search != NULL)
    {
      GhosttySelection match = { 0 };
      /* libghostty's "next" walks towards older output. */
      if ((backwards ? ghostty_search_select_next (self->plain_search)
                     : ghostty_search_select_prev (self->plain_search)) != GHOSTTY_SUCCESS
          || ghostty_search_get (self->plain_search, GHOSTTY_SEARCH_DATA_SELECTED_MATCH, &match) != GHOSTTY_SUCCESS)
        return FALSE;
      set_selection (self, &match);
      update_adjustment (self);  /* the search scrolled the viewport if needed */
      return TRUE;
    }
  if (self->search == NULL)
    return FALSE;
  lines = screen_lines (self);
  n = (int) g_strv_length (lines);
  if (n == 0)
    {
      g_strfreev (lines);
      return FALSE;
    }
  start_row = self->search_row >= 0 ? MIN (self->search_row, n - 1) : (backwards ? n - 1 : 0);
  for (int step = 0; step <= n && found_row < 0; step++)
    {
      int row = backwards ? (start_row - step + n) % n : (start_row + step) % n;
      GMatchInfo *match = NULL;
      int best_start = -1, best_end = -1;
      g_regex_match (self->search, lines[row], 0, &match);
      while (g_match_info_matches (match))
        {
          int s, e, column;
          g_match_info_fetch_pos (match, 0, &s, &e);
          if (e > s)
            {
              column = column_of (lines[row], s);
              gboolean after = step > 0 || self->search_row < 0 || column > self->search_column;
              gboolean before = step > 0 || self->search_row < 0 || column < self->search_column;
              if (!backwards && after)
                {
                  best_start = s;
                  best_end = e;
                  break;
                }
              if (backwards && before)
                {
                  best_start = s;
                  best_end = e;  /* keep going: the last one before wins */
                }
            }
          g_match_info_next (match, NULL);
        }
      g_match_info_free (match);
      if (best_start >= 0)
        {
          found_row = row;
          found_start = column_of (lines[row], best_start);
          found_end = column_of (lines[row], best_end);
        }
    }
  g_strfreev (lines);
  if (found_row < 0)
    return FALSE;
  self->search_row = found_row;
  self->search_column = found_start;
  return select_hit (self, found_row, found_start, found_end);
}

/* -------------------------------------------------------------- links */

/* The OSC 8 link of the cell under a grid position (see to_grid()). */
static char *
hyperlink_at_grid (GtkGhosttyTerminal *self, double x, double y)
{
  GhosttyGridRef ref;
  char buf[512];
  size_t length = 0;
  GhosttyResult result;
  if (!viewport_ref (self, x, y, &ref))
    return NULL;
  result = ghostty_grid_ref_hyperlink_uri (&ref, (uint8_t *) buf, sizeof buf, &length);
  if (result == GHOSTTY_OUT_OF_SPACE && length <= 65536)
    {
      char *big = g_malloc (length);
      char *uri = NULL;
      if (ghostty_grid_ref_hyperlink_uri (&ref, (uint8_t *) big, length, &length) == GHOSTTY_SUCCESS && length > 0)
        uri = g_strndup (big, length);
      g_free (big);
      return uri;
    }
  return result == GHOSTTY_SUCCESS && length > 0 ? g_strndup (buf, length) : NULL;
}

/**
 * gtk_ghostty_terminal_hyperlink_at:
 * @self: the terminal
 * @x: widget x
 * @y: widget y
 *
 * The link a program attached to the text (OSC 8) at a position, for example
 * to open it on a click. For links that are only text, see
 * [method@GtkGhostty.Terminal.get_line_at].
 *
 * Returns: (transfer full) (nullable): the OSC 8 link of the cell under
 *   (`x`, `y`), or `NULL`
 */
char *
gtk_ghostty_terminal_hyperlink_at (GtkGhosttyTerminal *self, double x, double y)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  to_grid (self, &x, &y);
  return hyperlink_at_grid (self, x, y);
}

/**
 * gtk_ghostty_terminal_get_line_at:
 * @self: the terminal
 * @x: widget x
 * @y: widget y
 * @column: (out) (optional): the cell column under `x`
 *
 * For finding plain-text links: the text of the row under (`x`, `y`).
 *
 * Returns: (transfer full): the row's text
 */
char *
gtk_ghostty_terminal_get_line_at (GtkGhosttyTerminal *self, double x, double y, guint *column)
{
  GhosttyPoint start = { GHOSTTY_POINT_TAG_VIEWPORT }, end = { GHOSTTY_POINT_TAG_VIEWPORT };
  GhosttySelection row = { 0 };
  guint cell_column, viewport_row;
  char *text;
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  to_grid (self, &x, &y);
  viewport_cell (self, x, y, &cell_column, &viewport_row);
  if (column != NULL)
    *column = cell_column;
  /* Only this row: cheap enough to run on pointer motion. */
  start.value.coordinate.y = end.value.coordinate.y = viewport_row;
  end.value.coordinate.x = (uint16_t) (self->columns - 1);
  if (ghostty_terminal_grid_ref (self->terminal, start, &row.start) != GHOSTTY_SUCCESS
      || ghostty_terminal_grid_ref (self->terminal, end, &row.end) != GHOSTTY_SUCCESS)
    return g_strdup ("");
  text = format_range (self, &row, GHOSTTY_FORMATTER_FORMAT_PLAIN, false);
  return text != NULL ? text : g_strdup ("");
}

/* The text of one row of the screen (history included), with the blanks at
 * its end if it goes on in the next, and whether it came from the last. */
static char *
whole_row (GtkGhosttyTerminal *self, gint64 screen_row, bool *goes_on, bool *continues)
{
  GhosttyPoint start = { GHOSTTY_POINT_TAG_SCREEN }, end = { GHOSTTY_POINT_TAG_SCREEN };
  GhosttySelection range = { 0 };
  GhosttyRow row;
  char *text;

  *goes_on = *continues = false;
  if (screen_row < 0)
    return NULL;
  start.value.coordinate.y = end.value.coordinate.y = (uint32_t) screen_row;
  end.value.coordinate.x = (uint16_t) (self->columns - 1);
  if (ghostty_terminal_grid_ref (self->terminal, start, &range.start) != GHOSTTY_SUCCESS
      || ghostty_terminal_grid_ref (self->terminal, end, &range.end) != GHOSTTY_SUCCESS)
    return NULL;
  if (ghostty_grid_ref_row (&range.start, &row) == GHOSTTY_SUCCESS)
    {
      ghostty_row_get (row, GHOSTTY_ROW_DATA_WRAP, goes_on);
      ghostty_row_get (row, GHOSTTY_ROW_DATA_WRAP_CONTINUATION, continues);
    }
  text = format_range (self, &range, GHOSTTY_FORMATTER_FORMAT_PLAIN, false);
  if (*goes_on && text != NULL)
    {
      GString *full = g_string_new (text);
      for (guint used = (guint) column_of (text, (int) strlen (text)), all = wrapped_columns (self, &range.end);
           used < all; used++)
        g_string_append_c (full, ' ');
      g_free (text);
      text = g_string_free (full, FALSE);
    }
  return text;
}

/**
 * gtk_ghostty_terminal_get_wrapped_line_at:
 * @self: the terminal
 * @x: widget x
 * @y: widget y
 * @row: (out) (optional): which of the line's rows (`x`, `y`) is in, from 0
 * @column: (out) (optional): the column under (`x`, `y`) in that row
 *
 * The line under (`x`, `y`) as the program printed it, which may take several rows of the terminal and
 * go on outside the view. A line break in the text stands where the terminal began a new row, so that
 * the caller knows what is where; it is no part of what was printed. For finding links, which
 * [method@GtkGhostty.Terminal.get_line_at] gives only a part of when they are wrapped.
 *
 * At most 50 rows are looked at in each direction.
 *
 * Returns: (transfer full): the text of the line's rows, a line break between them
 *
 * Since: 0.13.0
 */
char *
gtk_ghostty_terminal_get_wrapped_line_at (GtkGhosttyTerminal *self, double x, double y, guint *row, guint *column)
{
  enum { FAR = 50 };
  GhosttyTerminalScrollbar bar = { 0 };
  GString *line;
  guint viewport_row, viewport_column;
  gint64 at, first;
  bool goes_on = false, continues = false;
  char *text;

  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  to_grid (self, &x, &y);
  viewport_cell (self, x, y, &viewport_column, &viewport_row);
  if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar) != GHOSTTY_SUCCESS)
    bar.offset = 0;
  at = first = (gint64) bar.offset + viewport_row;
  for (;;)
    {
      g_free (whole_row (self, first, &goes_on, &continues));
      if (!continues || first == 0 || at - first == FAR)
        break;
      first--;
    }
  line = g_string_new (NULL);
  for (gint64 next = first; next <= at + FAR; next++)
    {
      text = whole_row (self, next, &goes_on, &continues);
      if (next > first)
        g_string_append_c (line, '\n');
      if (text != NULL)
        g_string_append (line, text);
      g_free (text);
      if (!goes_on)
        break;
    }
  if (row != NULL)
    *row = (guint) (at - first);
  if (column != NULL)
    *column = viewport_column;
  return g_string_free (line, FALSE);
}

/**
 * gtk_ghostty_terminal_hyperlink_extent_at:
 * @self: the terminal
 * @x: widget x
 * @y: widget y
 * @start_column: (out) (optional): the link's first column on that row
 * @end_column: (out) (optional): the column after its last one
 *
 * Where the OSC 8 link under (`x`, `y`) begins and ends on its row: the
 * neighbouring cells that carry the same URI.
 *
 * Returns: `TRUE` when there is a link under (`x`, `y`)
 *
 * Since: 0.5.0
 */
gboolean
gtk_ghostty_terminal_hyperlink_extent_at (GtkGhosttyTerminal *self, double x, double y,
                                          guint *start_column, guint *end_column)
{
  guint column, row, start, end;
  char *uri;
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  to_grid (self, &x, &y);
  uri = hyperlink_at_grid (self, x, y);
  if (uri == NULL)
    return FALSE;
  viewport_cell (self, x, y, &column, &row);
  start = column;
  end = column + 1;
  {
    int cw = MAX (1, self->cell_width);
    double cy = ((double) row + 0.5) * MAX (1, self->cell_height);
    while (start > 0)
      {
        char *other = hyperlink_at_grid (self, ((double) start - 0.5) * cw, cy);
        gboolean same = g_strcmp0 (other, uri) == 0;
        g_free (other);
        if (!same)
          break;
        start--;
      }
    while (end < self->columns)
      {
        char *other = hyperlink_at_grid (self, ((double) end + 0.5) * cw, cy);
        gboolean same = g_strcmp0 (other, uri) == 0;
        g_free (other);
        if (!same)
          break;
        end++;
      }
  }
  g_free (uri);
  if (start_column != NULL)
    *start_column = start;
  if (end_column != NULL)
    *end_column = end;
  return TRUE;
}

/**
 * gtk_ghostty_terminal_set_hovered_link:
 * @self: the terminal
 * @y: widget y of the row the link is on
 * @start_column: the link's first column
 * @end_column: the column after its last one
 *
 * Underlines a link the pointer is over, as VTE does for its matches and
 * OSC 8 links. Applications find plain-text links themselves (see
 * [method@GtkGhostty.Terminal.get_line_at]) and OSC 8 ones with
 * [method@GtkGhostty.Terminal.hyperlink_extent_at]. The underline stays with its
 * text when the view scrolls; a resize removes it. Call
 * [method@GtkGhostty.Terminal.clear_hovered_link] when the pointer leaves it.
 *
 * Since: 0.5.0
 */
void
gtk_ghostty_terminal_set_hovered_link (GtkGhosttyTerminal *self, double y, guint start_column, guint end_column)
{
  gtk_ghostty_terminal_set_hovered_link_rows (self, y, 0, start_column, 1, end_column);
}

/**
 * gtk_ghostty_terminal_set_hovered_link_rows:
 * @self: the terminal
 * @y: widget y of the pointer
 * @rows_before: how many rows above the pointer's the link begins
 * @start_column: its first column there
 * @rows: how many rows it takes, at least 1
 * @end_column: the column after its last one, in the last row
 *
 * As [method@GtkGhostty.Terminal.set_hovered_link], for a link that is wrapped over several rows: see
 * [method@GtkGhostty.Terminal.get_wrapped_line_at].
 *
 * Since: 0.13.0
 */
void
gtk_ghostty_terminal_set_hovered_link_rows (GtkGhosttyTerminal *self, double y, guint rows_before,
                                            guint start_column, guint rows, guint end_column)
{
  GhosttyTerminalScrollbar bar = { 0 };
  guint column, row;
  gint64 first;

  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  viewport_cell (self, 0, y - self->padding_y, &column, &row);
  if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar) != GHOSTTY_SUCCESS)
    bar.offset = 0;
  first = (gint64) bar.offset + row - rows_before;
  if (rows == 0 || first < 0 || (rows == 1 && end_column <= start_column))
    {
      gtk_ghostty_terminal_clear_hovered_link (self);
      return;
    }
  if (first == self->hover_row && rows == self->hover_rows && start_column == self->hover_start
      && end_column == self->hover_end)
    return;
  self->hover_row = first;
  self->hover_rows = rows;
  self->hover_start = start_column;
  self->hover_end = end_column;
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

/**
 * gtk_ghostty_terminal_select_rows:
 * @self: the terminal
 * @y: widget y of a point in the text
 * @rows_before: how many rows above that point the text begins
 * @start_column: its first column there
 * @rows: how many rows it takes, at least 1
 * @end_column: the column after its last one, in the last row
 *
 * Selects text by its place, which is given as to [method@GtkGhostty.Terminal.set_hovered_link_rows].
 *
 * Returns: `FALSE` if there is no such place, and nothing changed
 *
 * Since: 0.13.0
 */
gboolean
gtk_ghostty_terminal_select_rows (GtkGhosttyTerminal *self, double y, guint rows_before, guint start_column,
                                  guint rows, guint end_column)
{
  GhosttyTerminalScrollbar bar = { 0 };
  GhosttyPoint from = { GHOSTTY_POINT_TAG_SCREEN }, to = { GHOSTTY_POINT_TAG_SCREEN };
  GhosttySelection selection = { 0 };
  guint column, row;
  gint64 first;

  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  viewport_cell (self, 0, y - self->padding_y, &column, &row);
  if (ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar) != GHOSTTY_SUCCESS)
    bar.offset = 0;
  first = (gint64) bar.offset + row - rows_before;
  if (rows == 0 || first < 0 || start_column >= self->columns || end_column == 0 || end_column > self->columns
      || (rows == 1 && end_column <= start_column))
    return FALSE;
  from.value.coordinate.x = (uint16_t) start_column;
  from.value.coordinate.y = (uint32_t) first;
  to.value.coordinate.x = (uint16_t) (end_column - 1);
  to.value.coordinate.y = (uint32_t) (first + rows - 1);
  if (ghostty_terminal_grid_ref (self->terminal, from, &selection.start) != GHOSTTY_SUCCESS
      || ghostty_terminal_grid_ref (self->terminal, to, &selection.end) != GHOSTTY_SUCCESS)
    return FALSE;
  set_selection (self, &selection);
  return TRUE;
}

/**
 * gtk_ghostty_terminal_clear_hovered_link:
 * @self: the terminal
 *
 * Removes the underline [method@GtkGhostty.Terminal.set_hovered_link] added.
 *
 * Since: 0.5.0
 */
void
gtk_ghostty_terminal_clear_hovered_link (GtkGhosttyTerminal *self)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  if (self->hover_row < 0)
    return;
  self->hover_row = -1;
  gtk_widget_queue_draw (GTK_WIDGET (self));
}

/* ------------------------------------------------------------ encoding */

/* libghostty-vt reads and writes UTF-8. With another encoding set, output is
 * converted to UTF-8 on the way in and everything the terminal sends on the
 * way out. The legacy encodings this is for keep ASCII where it is, so
 * escape sequences pass unchanged. */

static void
append_converted (GIConv cd, const char *data, gsize length, GByteArray *out, gboolean to_utf8,
                  GByteArray *incomplete)
{
  char buffer[4096];
  char *in = (char *) data;
  gsize in_left = length;
  while (in_left > 0)
    {
      char *outp = buffer;
      gsize out_left = sizeof buffer;
      gsize result = g_iconv (cd, &in, &in_left, &outp, &out_left);
      int error = errno;
      g_byte_array_append (out, (const guint8 *) buffer, sizeof buffer - out_left);
      if (result != (gsize) -1)
        break;
      if (error == E2BIG)
        continue;
      if (error == EINVAL && incomplete != NULL)
        {
          /* A character split across reads: finish it next time. */
          g_byte_array_append (incomplete, (const guint8 *) in, in_left);
          break;
        }
      /* Invalid or unrepresentable: one replacement, then resynchronise. */
      if (to_utf8)
        g_byte_array_append (out, (const guint8 *) "\xEF\xBF\xBD", 3);
      else
        g_byte_array_append (out, (const guint8 *) "?", 1);
      if (to_utf8 || error == EINVAL)
        {
          in++;
          in_left--;
        }
      else
        {
          const char *next = g_utf8_find_next_char (in, in + in_left);
          gsize skip = next != NULL ? (gsize) (next - in) : in_left;
          in += skip;
          in_left -= skip;
        }
      g_iconv (cd, NULL, NULL, NULL, NULL);
    }
}

/* Program output in the set encoding -> UTF-8 for libghostty-vt. */
static GByteArray *
decode_output (GtkGhosttyTerminal *self, const guint8 *data, gsize length)
{
  GByteArray *input = g_byte_array_new ();
  GByteArray *out = g_byte_array_sized_new (length + 16);
  g_byte_array_append (input, self->undecoded->data, self->undecoded->len);
  g_byte_array_append (input, data, length);
  g_byte_array_set_size (self->undecoded, 0);
  append_converted (self->decoder, (const char *) input->data, input->len, out, TRUE, self->undecoded);
  g_byte_array_unref (input);
  return out;
}

/* What the terminal sends, UTF-8 -> the set encoding. Bytes that are not
 * UTF-8 text (legacy X10 mouse reports) go through as they are. */
static GByteArray *
encode_input (GtkGhosttyTerminal *self, const guint8 *data, gsize length)
{
  GByteArray *out = g_byte_array_sized_new (length);
  const char *p = (const char *) data, *end = p + length;
  while (p < end)
    {
      const char *valid_end = NULL;
      g_utf8_validate_len (p, (gsize) (end - p), &valid_end);
      if (valid_end > p)
        {
          append_converted (self->encoder, p, (gsize) (valid_end - p), out, FALSE, NULL);
          p = valid_end;
        }
      if (p < end)
        {
          g_byte_array_append (out, (const guint8 *) p, 1);
          p++;
        }
    }
  return out;
}

/**
 * gtk_ghostty_terminal_set_encoding:
 * @self: the terminal
 * @encoding: (nullable): the program's character encoding (an iconv name
 *   such as "ISO-8859-1", "Shift_JIS" or "GBK"), or `NULL` for UTF-8
 *
 * For programs and hosts that do not use UTF-8. Encodings that keep ASCII
 * as it is work; UTF-16 and other non-ASCII-compatible ones do not.
 * "Shift_JIS" means Windows' CP932, which keeps the backslash.
 *
 * Returns: `FALSE` (and the encoding unchanged) when it is not known
 *
 * Since: 0.3.0
 */
gboolean
gtk_ghostty_terminal_set_encoding (GtkGhosttyTerminal *self, const char *encoding)
{
  GIConv decoder = (GIConv) -1, encoder = (GIConv) -1;
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  if (encoding != NULL && (encoding[0] == '\0' || g_ascii_strcasecmp (encoding, "UTF-8") == 0
                           || g_ascii_strcasecmp (encoding, "UTF8") == 0))
    encoding = NULL;
  if (g_strcmp0 (encoding, self->encoding) == 0)
    return TRUE;
  if (encoding != NULL)
    {
      /* iconv's SHIFT_JIS is JIS X 0201 Roman: 0x5C is a yen sign and 0x7E an
       * overline, which breaks ESC \ and every backslash typed. Shift_JIS as
       * used in practice is Windows' CP932, which keeps ASCII. */
      const char *iconv_name = encoding;
      if (g_ascii_strcasecmp (encoding, "Shift_JIS") == 0 || g_ascii_strcasecmp (encoding, "SHIFT-JIS") == 0
          || g_ascii_strcasecmp (encoding, "SJIS") == 0)
        iconv_name = "CP932";
      decoder = g_iconv_open ("UTF-8", iconv_name);
      encoder = g_iconv_open (iconv_name, "UTF-8");
      if (decoder == (GIConv) -1 || encoder == (GIConv) -1)
        {
          if (decoder != (GIConv) -1)
            g_iconv_close (decoder);
          if (encoder != (GIConv) -1)
            g_iconv_close (encoder);
          return FALSE;
        }
    }
  if (self->decoder != (GIConv) -1)
    g_iconv_close (self->decoder);
  if (self->encoder != (GIConv) -1)
    g_iconv_close (self->encoder);
  self->decoder = decoder;
  self->encoder = encoder;
  g_byte_array_set_size (self->undecoded, 0);
  g_free (self->encoding);
  self->encoding = g_strdup (encoding);
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_ENCODING]);
  return TRUE;
}

/**
 * gtk_ghostty_terminal_get_encoding:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:encoding].
 *
 * Returns: (nullable): the encoding set with
 *   [method@GtkGhostty.Terminal.set_encoding], `NULL` for UTF-8
 *
 * Since: 0.3.0
 */
const char *
gtk_ghostty_terminal_get_encoding (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  return self->encoding;
}

/**
 * gtk_ghostty_terminal_set_option_as_alt:
 * @self: the terminal
 * @option_as_alt: what the macOS Option key means
 *
 * With `GTK_GHOSTTY_OPTION_AS_ALT_NEVER` (the default, as in Terminal.app)
 * Option types the character the keyboard layout gives it ("|" on
 * Option+Shift+L with a French layout, "@" on Option+G with a German one).
 * With `GTK_GHOSTTY_OPTION_AS_ALT_ALWAYS` it acts as Alt (Meta) for shells and
 * editors: Option+B sends ESC b. LEFT and RIGHT make only that Option key
 * Alt and leave the other for characters. Only macOS has an Option key;
 * elsewhere this has no effect.
 *
 * Since: 0.4.0
 */
void
gtk_ghostty_terminal_set_option_as_alt (GtkGhosttyTerminal *self, GtkGhosttyOptionAsAlt option_as_alt)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  g_return_if_fail (option_as_alt <= GTK_GHOSTTY_OPTION_AS_ALT_RIGHT);
  if (option_as_alt == self->option_as_alt)
    return;
  self->option_as_alt = option_as_alt;
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_OPTION_AS_ALT]);
}

/**
 * gtk_ghostty_terminal_get_option_as_alt:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:option-as-alt].
 *
 * Returns: what Option means
 *
 * Since: 0.4.0
 */
GtkGhosttyOptionAsAlt
gtk_ghostty_terminal_get_option_as_alt (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), GTK_GHOSTTY_OPTION_AS_ALT_NEVER);
  return self->option_as_alt;
}

/**
 * gtk_ghostty_terminal_set_wheel_scroll_lines:
 * @self: the terminal
 * @lines: history rows a mouse-wheel notch scrolls (1-20)
 *
 * Sets [property@GtkGhostty.Terminal:wheel-scroll-lines].
 *
 * Since: 0.3.0
 */
void
gtk_ghostty_terminal_set_wheel_scroll_lines (GtkGhosttyTerminal *self, guint lines)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  lines = CLAMP (lines, 1, 20);
  if (lines == self->wheel_lines)
    return;
  self->wheel_lines = lines;
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_WHEEL_SCROLL_LINES]);
}

/**
 * gtk_ghostty_terminal_get_wheel_scroll_lines:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:wheel-scroll-lines].
 *
 * Returns: rows per wheel notch
 *
 * Since: 0.3.0
 */
guint
gtk_ghostty_terminal_get_wheel_scroll_lines (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), 3);
  return self->wheel_lines;
}

/**
 * gtk_ghostty_terminal_set_touchpad_scroll_speed:
 * @self: the terminal
 * @speed: how far to scroll for a finger's travel, 0.1 to 10; 1 follows it
 *
 * Sets [property@GtkGhostty.Terminal:touchpad-scroll-speed].
 *
 * Since: 0.12.0
 */
void
gtk_ghostty_terminal_set_touchpad_scroll_speed (GtkGhosttyTerminal *self, double speed)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  speed = CLAMP (speed, 0.1, 10.0);
  if (speed == self->touchpad_speed)
    return;
  self->touchpad_speed = speed;
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_TOUCHPAD_SCROLL_SPEED]);
}

/**
 * gtk_ghostty_terminal_get_touchpad_scroll_speed:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:touchpad-scroll-speed].
 *
 * Returns: the speed, 1 being as far as the finger moves
 *
 * Since: 0.12.0
 */
double
gtk_ghostty_terminal_get_touchpad_scroll_speed (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), 1.0);
  return self->touchpad_speed;
}

/**
 * gtk_ghostty_terminal_get_selected_html:
 * @self: the terminal
 *
 * The selection as HTML that keeps its colours and styles (what
 * [method@GtkGhostty.Terminal.copy_clipboard] offers besides plain text).
 *
 * Returns: (transfer full) (nullable): the HTML, or `NULL` without a selection
 *
 * Since: 0.3.0
 */
char *
gtk_ghostty_terminal_get_selected_html (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  return format_selection (self, GHOSTTY_FORMATTER_FORMAT_HTML);
}

/**
 * gtk_ghostty_terminal_get_current_directory_uri:
 * @self: the terminal
 *
 * The working directory the shell last reported (OSC 7, OSC 9 or iTerm2's
 * OSC 1337 CurrentDir), as it sent it: for OSC 7 a `file://host/path` URI,
 * for the others usually a bare path. Shells report it when configured to,
 * as with VTE's vte.sh.
 *
 * Returns: (nullable): the directory, or `NULL` until the shell reports one
 *
 * Since: 0.3.0
 */
const char *
gtk_ghostty_terminal_get_current_directory_uri (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  return self->current_directory_uri;
}

/**
 * gtk_ghostty_terminal_get_selected_text:
 * @self: the terminal
 *
 * What [method@GtkGhostty.Terminal.copy_clipboard] would copy, with lines the terminal
 * wrapped joined again.
 *
 * Returns: (transfer full) (nullable): the selection as Ghostty copies it
 *   (soft-wrapped lines joined, trailing blanks trimmed), or `NULL`
 */
char *
gtk_ghostty_terminal_get_selected_text (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  return selected_text (self);
}

/**
 * gtk_ghostty_terminal_has_selection:
 * @self: the terminal
 *
 * Whether text is selected, for example to enable a Copy action.
 *
 * Returns: whether text is selected
 */
gboolean
gtk_ghostty_terminal_has_selection (GtkGhosttyTerminal *self)
{
  GhosttySelection selection = { 0 };
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  return ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_SELECTION, &selection) == GHOSTTY_SUCCESS;
}

/**
 * gtk_ghostty_terminal_select_all:
 * @self: the terminal
 *
 * Selects the whole screen, history included.
 */
void
gtk_ghostty_terminal_select_all (GtkGhosttyTerminal *self)
{
  GhosttySelection selection = { 0 };
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  if (ghostty_terminal_select_all (self->terminal, &selection) == GHOSTTY_SUCCESS)
    set_selection (self, &selection);
}

/**
 * gtk_ghostty_terminal_unselect_all:
 * @self: the terminal
 *
 * Clears the selection.
 */
void
gtk_ghostty_terminal_unselect_all (GtkGhosttyTerminal *self)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  set_selection (self, NULL);
}

/**
 * gtk_ghostty_terminal_set_context_menu_model:
 * @self: the terminal
 * @model: (nullable): the menu, or `NULL` for none
 *
 * Sets [property@GtkGhostty.Terminal:context-menu-model].
 *
 * Since: 0.9.0
 */
void
gtk_ghostty_terminal_set_context_menu_model (GtkGhosttyTerminal *self, GMenuModel *model)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  g_return_if_fail (model == NULL || G_IS_MENU_MODEL (model));
  if (!g_set_object (&self->context_menu_model, model))
    return;
  g_clear_pointer (&self->context_menu, gtk_widget_unparent);
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_CONTEXT_MENU_MODEL]);
}

/**
 * gtk_ghostty_terminal_get_context_menu_model:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:context-menu-model].
 *
 * Returns: (transfer none) (nullable): [property@GtkGhostty.Terminal:context-menu-model]
 *
 * Since: 0.9.0
 */
GMenuModel *
gtk_ghostty_terminal_get_context_menu_model (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  return self->context_menu_model;
}

/**
 * gtk_ghostty_terminal_popup_context_menu:
 * @self: the terminal
 *
 * Opens the context menu at the cursor, for the keyboard (Menu, Shift+F10).
 *
 * Returns: `FALSE` when there is no [property@GtkGhostty.Terminal:context-menu-model]
 *
 * Since: 0.9.0
 */
gboolean
gtk_ghostty_terminal_popup_context_menu (GtkGhosttyTerminal *self)
{
  uint16_t column = 0, row = 0;

  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_X, &column);
  ghostty_terminal_get (self->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_Y, &row);
  return popup_context_menu (self, self->padding_x + (column + 1) * self->cell_width,
                             self->padding_y + (row + 1) * self->cell_height);
}

/**
 * gtk_ghostty_terminal_reset:
 * @self: the terminal
 *
 * Resets the terminal in full, as a program's RIS would and more: modes,
 * colours, the screen and the scrollback, the progress a program reported
 * and the pointer it chose. For a terminal left in a bad
 * state; the program running in it is not told.
 *
 * Since: 0.9.0
 */
void
gtk_ghostty_terminal_reset (GtkGhosttyTerminal *self)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  release_output (self);
  ghostty_terminal_reset (self->terminal);
  /* What that leaves as the program set it: its progress and its pointer. */
  ghostty_terminal_vt_write (self->terminal, text_pointer, sizeof text_pointer - 1);
  if (self->progress_state != GTK_GHOSTTY_PROGRESS_STATE_NONE)
    {
      self->progress_state = GTK_GHOSTTY_PROGRESS_STATE_NONE;
      self->progress = -1;
      self->pending_progress = TRUE;
    }
  set_selection (self, NULL);
  flush_effects (self);
  update_adjustment (self);
  gtk_widget_queue_draw (GTK_WIDGET (self));
  g_signal_emit (self, signals[SIGNAL_CONTENTS_CHANGED], 0);
}

/**
 * gtk_ghostty_terminal_clear:
 * @self: the terminal
 *
 * Erases the screen and the scrollback and puts the cursor at the top
 * left; modes and colours stay. A shell at its prompt can then be asked to
 * draw it again (Ctrl+L), which is up to the caller.
 *
 * Since: 0.9.0
 */
void
gtk_ghostty_terminal_clear (GtkGhosttyTerminal *self)
{
  static const guint8 clear[] = "\033[H\033[2J\033[3J";

  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  release_output (self);
  set_selection (self, NULL);
  ghostty_terminal_vt_write (self->terminal, clear, sizeof clear - 1);
  flush_effects (self);
  update_adjustment (self);
  gtk_widget_queue_draw (GTK_WIDGET (self));
  g_signal_emit (self, signals[SIGNAL_CONTENTS_CHANGED], 0);
}

/**
 * gtk_ghostty_terminal_set_padding:
 * @self: the terminal
 * @x: pixels at the left and the right
 * @y: pixels at the top and the bottom
 *
 * Sets [property@GtkGhostty.Terminal:padding-x] and [property@GtkGhostty.Terminal:padding-y].
 *
 * Since: 0.10.0
 */
void
gtk_ghostty_terminal_set_padding (GtkGhosttyTerminal *self, guint x, guint y)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  x = MIN (x, 200);
  y = MIN (y, 200);
  g_object_freeze_notify (G_OBJECT (self));
  if (x != self->padding_x)
    {
      self->padding_x = x;
      g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_PADDING_X]);
    }
  if (y != self->padding_y)
    {
      self->padding_y = y;
      g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_PADDING_Y]);
    }
  g_object_thaw_notify (G_OBJECT (self));
  gtk_widget_queue_resize (GTK_WIDGET (self));
}

#define BOOL_PROPERTY(name, field, prop) \
void \
gtk_ghostty_terminal_set_##name (GtkGhosttyTerminal *self, gboolean value) \
{ \
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self)); \
  value = !!value; \
  if (self->field == value) \
    return; \
  self->field = value; \
  g_object_notify_by_pspec (G_OBJECT (self), properties[prop]); \
} \
\
gboolean \
gtk_ghostty_terminal_get_##name (GtkGhosttyTerminal *self) \
{ \
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE); \
  return self->field; \
}

/**
 * gtk_ghostty_terminal_set_scroll_on_keystroke:
 * @self: the terminal
 * @value: whether typing scrolls back to the bottom
 *
 * Sets [property@GtkGhostty.Terminal:scroll-on-keystroke].
 *
 * Since: 0.10.0
 */
/**
 * gtk_ghostty_terminal_get_scroll_on_keystroke:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:scroll-on-keystroke].
 *
 * Returns: [property@GtkGhostty.Terminal:scroll-on-keystroke]
 *
 * Since: 0.10.0
 */
BOOL_PROPERTY (scroll_on_keystroke, scroll_on_keystroke, PROP_SCROLL_ON_KEYSTROKE)

/**
 * gtk_ghostty_terminal_set_scroll_on_output:
 * @self: the terminal
 * @value: whether new output scrolls back to the bottom
 *
 * Sets [property@GtkGhostty.Terminal:scroll-on-output].
 *
 * Since: 0.10.0
 */
/**
 * gtk_ghostty_terminal_get_scroll_on_output:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:scroll-on-output].
 *
 * Returns: [property@GtkGhostty.Terminal:scroll-on-output]
 *
 * Since: 0.10.0
 */
BOOL_PROPERTY (scroll_on_output, scroll_on_output, PROP_SCROLL_ON_OUTPUT)

/**
 * gtk_ghostty_terminal_set_copy_on_select:
 * @self: the terminal
 * @value: the setting
 *
 * Sets [property@GtkGhostty.Terminal:copy-on-select].
 *
 * Since: 0.10.0
 */
/**
 * gtk_ghostty_terminal_get_copy_on_select:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:copy-on-select].
 *
 * Returns: [property@GtkGhostty.Terminal:copy-on-select]
 *
 * Since: 0.10.0
 */
BOOL_PROPERTY (copy_on_select, copy_on_select, PROP_COPY_ON_SELECT)

/**
 * gtk_ghostty_terminal_set_right_click_paste:
 * @self: the terminal
 * @value: the setting
 *
 * Sets [property@GtkGhostty.Terminal:right-click-paste].
 *
 * Since: 0.10.0
 */
/**
 * gtk_ghostty_terminal_get_right_click_paste:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:right-click-paste].
 *
 * Returns: [property@GtkGhostty.Terminal:right-click-paste]
 *
 * Since: 0.10.0
 */
BOOL_PROPERTY (right_click_paste, right_click_paste, PROP_RIGHT_CLICK_PASTE)

/**
 * gtk_ghostty_terminal_set_backspace_binding:
 * @self: the terminal
 * @binding: what the Backspace key sends
 *
 * Sets [property@GtkGhostty.Terminal:backspace-binding].
 *
 * Since: 0.10.0
 */
void
gtk_ghostty_terminal_set_backspace_binding (GtkGhosttyTerminal *self, GtkGhosttyEraseBinding binding)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  if (self->backspace_binding == binding)
    return;
  self->backspace_binding = binding;
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_BACKSPACE_BINDING]);
}

/**
 * gtk_ghostty_terminal_get_backspace_binding:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:backspace-binding].
 *
 * Returns: [property@GtkGhostty.Terminal:backspace-binding]
 *
 * Since: 0.10.0
 */
GtkGhosttyEraseBinding
gtk_ghostty_terminal_get_backspace_binding (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), GTK_GHOSTTY_ERASE_AUTO);
  return self->backspace_binding;
}

/**
 * gtk_ghostty_terminal_set_delete_binding:
 * @self: the terminal
 * @binding: what the Delete key sends
 *
 * Sets [property@GtkGhostty.Terminal:delete-binding].
 *
 * Since: 0.10.0
 */
void
gtk_ghostty_terminal_set_delete_binding (GtkGhosttyTerminal *self, GtkGhosttyEraseBinding binding)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  if (self->delete_binding == binding)
    return;
  self->delete_binding = binding;
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_DELETE_BINDING]);
}

/**
 * gtk_ghostty_terminal_get_delete_binding:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:delete-binding].
 *
 * Returns: [property@GtkGhostty.Terminal:delete-binding]
 *
 * Since: 0.10.0
 */
GtkGhosttyEraseBinding
gtk_ghostty_terminal_get_delete_binding (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), GTK_GHOSTTY_ERASE_AUTO);
  return self->delete_binding;
}

/**
 * gtk_ghostty_terminal_copy_clipboard:
 * @self: the terminal
 *
 * Copies the selection to the clipboard. Bind it to a shortcut of your
 * choice (Ctrl+Shift+C is common); the widget binds none.
 */
void
gtk_ghostty_terminal_copy_clipboard (GtkGhosttyTerminal *self)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  check_selection (self);
  copy_to (self, gtk_widget_get_clipboard (GTK_WIDGET (self)));
}

/**
 * gtk_ghostty_terminal_paste_clipboard:
 * @self: the terminal
 *
 * Reads the clipboard and pastes it as [method@GtkGhostty.Terminal.paste_text]
 * does. For text that could run commands by itself,
 * [signal@GtkGhostty.Terminal::unsafe-paste] is emitted first.
 */
void
gtk_ghostty_terminal_paste_clipboard (GtkGhosttyTerminal *self)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  paste_from (self, gtk_widget_get_clipboard (GTK_WIDGET (self)));
}

/**
 * gtk_ghostty_terminal_scroll_lines:
 * @self: the terminal
 * @lines: rows to scroll, negative towards older output
 *
 * Scrolls the view through the history, as the mouse wheel does.
 */
void
gtk_ghostty_terminal_scroll_lines (GtkGhosttyTerminal *self, int lines)
{
  GhosttyTerminalScrollViewport behavior = { GHOSTTY_TERMINAL_SCROLL_VIEWPORT_DELTA };
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  behavior.value.delta = lines;
  scroll_viewport (self, behavior);
}

/**
 * gtk_ghostty_terminal_scroll_to_prompt:
 * @self: the terminal
 * @prompts: how many shell prompts to move: negative towards older output
 *
 * Scrolls the view to an earlier (or later) shell prompt. Needs the shell
 * to mark its prompts (OSC 133, shell integration); without marks nothing
 * moves.
 *
 * Since: 0.8.0
 */
void
gtk_ghostty_terminal_scroll_to_prompt (GtkGhosttyTerminal *self, int prompts)
{
  GhosttyTerminalScrollViewport behavior = { GHOSTTY_TERMINAL_SCROLL_VIEWPORT_DELTA_PROMPT };
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  behavior.value.delta_prompt = prompts;
  scroll_viewport (self, behavior);
}

/**
 * gtk_ghostty_terminal_scroll_to_bottom:
 * @self: the terminal
 *
 * Scrolls the view back to the newest output (the program's screen).
 */
void
gtk_ghostty_terminal_scroll_to_bottom (GtkGhosttyTerminal *self)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  scroll_to_bottom (self);
}

/**
 * gtk_ghostty_terminal_get_text:
 * @self: the terminal
 *
 * Everything in the terminal as plain text, history included. A line the
 * terminal wrapped is one line per row.
 *
 * Returns: (transfer full): the screen and its history as plain text
 */
char *
gtk_ghostty_terminal_get_text (GtkGhosttyTerminal *self)
{
  GhosttyFormatter formatter = NULL;
  uint8_t *ptr = NULL;
  size_t len = 0;
  char *text;

  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  if (ghostty_formatter_terminal_new (NULL, &formatter, self->terminal) != GHOSTTY_SUCCESS)
    return g_strdup ("");
  if (ghostty_formatter_format_alloc (formatter, NULL, &ptr, &len) != GHOSTTY_SUCCESS)
    {
      ghostty_formatter_free (formatter);
      return g_strdup ("");
    }
  /* Empty output comes back as a NULL buffer. */
  text = ptr != NULL ? g_strndup ((const char *) ptr, len) : g_strdup ("");
  ghostty_free (NULL, ptr, len);
  ghostty_formatter_free (formatter);
  return text;
}

/**
 * gtk_ghostty_terminal_get_columns:
 * @self: the terminal
 *
 * The width of the grid in cells. It follows the size GTK gives the widget.
 *
 * Returns: the number of columns in the grid
 */
guint
gtk_ghostty_terminal_get_columns (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), 0);
  return self->columns;
}

/**
 * gtk_ghostty_terminal_get_rows:
 * @self: the terminal
 *
 * The height of the grid in cells. It follows the size GTK gives the widget.
 *
 * Returns: the number of visible rows in the grid
 */
guint
gtk_ghostty_terminal_get_rows (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), 0);
  return self->n_rows;
}

/**
 * gtk_ghostty_terminal_set_grid_size:
 * @self: the terminal
 * @columns: columns
 * @rows: rows
 *
 * Resizes the terminal grid, and makes `columns` by `rows` its natural size,
 * so a window that has not been given a size opens fitting it (as
 * vte_terminal_set_size() does). Once shown, an allocated widget sets its
 * grid from the allocation.
 */
void
gtk_ghostty_terminal_set_grid_size (GtkGhosttyTerminal *self, guint columns, guint rows)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  ensure_metrics (self);
  apply_grid_size (self, columns, rows);
  /* Also the natural size, so a window not yet sized opens fitting it. */
  self->natural_columns = MAX (1, columns);
  self->natural_rows = MAX (1, rows);
  gtk_widget_queue_resize (GTK_WIDGET (self));
}

/**
 * gtk_ghostty_terminal_get_cell_size:
 * @self: the terminal
 * @width: (out) (optional): a cell's width in pixels
 * @height: (out) (optional): a cell's height in pixels
 *
 * The size of one cell with the current font.
 *
 * Since: 0.10.0
 */
void
gtk_ghostty_terminal_get_cell_size (GtkGhosttyTerminal *self, guint *width, guint *height)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  ensure_metrics (self);
  if (width != NULL)
    *width = (guint) self->cell_width;
  if (height != NULL)
    *height = (guint) self->cell_height;
}

/**
 * gtk_ghostty_terminal_get_title:
 * @self: the terminal
 *
 * The window title the program set (OSC 0 or 2).
 *
 * Returns: (nullable): the title, or `NULL` before the program sets one
 */
const char *
gtk_ghostty_terminal_get_title (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  return self->title;
}

/**
 * gtk_ghostty_terminal_get_progress_state:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:progress-state].
 *
 * Returns: what the program last reported of its progress
 *
 * Since: 0.12.0
 */
GtkGhosttyProgressState
gtk_ghostty_terminal_get_progress_state (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), GTK_GHOSTTY_PROGRESS_STATE_NONE);
  return self->progress_state;
}

/**
 * gtk_ghostty_terminal_get_progress:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:progress].
 *
 * Returns: how far the program says it is, 0 to 100, or -1 if it did not say
 *
 * Since: 0.12.0
 */
int
gtk_ghostty_terminal_get_progress (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), -1);
  return self->progress;
}

/**
 * gtk_ghostty_terminal_get_pointer_shape:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:pointer-shape].
 *
 * Returns: the name of the pointer the program asked for, `"text"` if none
 *
 * Since: 0.12.0
 */
const char *
gtk_ghostty_terminal_get_pointer_shape (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), "text");
  return pointer_shape_name (self->pointer_shape);
}

/**
 * gtk_ghostty_terminal_set_font_desc:
 * @self: the terminal
 * @font_desc: (nullable): a monospace font, or `NULL` for the default one
 *
 * Sets the font. A description without a size gets 11 points. The grid is
 * recomputed, so [signal@GtkGhostty.Terminal::size-changed] follows once allocated.
 */
void
gtk_ghostty_terminal_set_font_desc (GtkGhosttyTerminal *self, const PangoFontDescription *font_desc)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  g_clear_pointer (&self->font, pango_font_description_free);
  self->font = font_desc != NULL ? pango_font_description_copy (font_desc)
                                 : pango_font_description_from_string (DEFAULT_FONT);
  if (pango_font_description_get_size (self->font) == 0)
    pango_font_description_set_size (self->font, 11 * PANGO_SCALE);
  self->metrics_valid = FALSE;
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_FONT_DESC]);
  gtk_widget_queue_resize (GTK_WIDGET (self));
}

/**
 * gtk_ghostty_terminal_get_font_desc:
 * @self: the terminal
 *
 * The font set with [method@GtkGhostty.Terminal.set_font_desc], before zooming.
 *
 * Returns: (transfer full): the font
 */
PangoFontDescription *
gtk_ghostty_terminal_get_font_desc (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), NULL);
  return pango_font_description_copy (self->font);
}

/**
 * gtk_ghostty_terminal_get_legacy_keyboard:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:legacy-keyboard].
 *
 * Returns: the [property@GtkGhostty.Terminal:legacy-keyboard] property
 */
gboolean
gtk_ghostty_terminal_get_legacy_keyboard (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), FALSE);
  return self->legacy_keyboard;
}

/**
 * gtk_ghostty_terminal_set_legacy_keyboard:
 * @self: the terminal
 * @legacy: whether to ignore the kitty keyboard protocol
 *
 * Set this when the byte stream goes through Windows ConPTY: it forwards a
 * program's kitty keyboard request but cannot parse kitty-encoded keys.
 */
void
gtk_ghostty_terminal_set_legacy_keyboard (GtkGhosttyTerminal *self, gboolean legacy)
{
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  legacy = !!legacy;
  if (self->legacy_keyboard == legacy)
    return;
  self->legacy_keyboard = legacy;
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_LEGACY_KEYBOARD]);
}

/**
 * gtk_ghostty_terminal_get_pull_history_on_grow:
 * @self: the terminal
 *
 * Gets [property@GtkGhostty.Terminal:pull-history-on-grow].
 *
 * Returns: the [property@GtkGhostty.Terminal:pull-history-on-grow] property
 */
gboolean
gtk_ghostty_terminal_get_pull_history_on_grow (GtkGhosttyTerminal *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_TERMINAL (self), TRUE);
  return self->pull_history_on_grow;
}

/**
 * gtk_ghostty_terminal_set_pull_history_on_grow:
 * @self: the terminal
 * @pull: whether growing the terminal brings scrollback rows back
 *
 * Turn this off when the program side keeps its own screen without
 * scrollback and repaints it after a resize (Windows ConPTY).
 */
void
gtk_ghostty_terminal_set_pull_history_on_grow (GtkGhosttyTerminal *self, gboolean pull)
{
  bool value;
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (self));
  pull = !!pull;
  if (self->pull_history_on_grow == pull)
    return;
  self->pull_history_on_grow = pull;
  value = pull;
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_RESIZE_PULL_SCROLLBACK, &value);
  g_object_notify_by_pspec (G_OBJECT (self), properties[PROP_PULL_HISTORY_ON_GROW]);
}

/* -------------------------------------------------------------- GObject */

static void
gtk_ghostty_terminal_get_property (GObject *object, guint prop_id, GValue *value, GParamSpec *pspec)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (object);
  switch (prop_id)
    {
    case PROP_COLUMNS: g_value_set_uint (value, self->columns); break;
    case PROP_ROWS: g_value_set_uint (value, self->n_rows); break;
    case PROP_TITLE: g_value_set_string (value, self->title); break;
    case PROP_PROGRESS_STATE: g_value_set_enum (value, self->progress_state); break;
    case PROP_PROGRESS: g_value_set_int (value, self->progress); break;
    case PROP_POINTER_SHAPE: g_value_set_string (value, pointer_shape_name (self->pointer_shape)); break;
    case PROP_LEGACY_KEYBOARD: g_value_set_boolean (value, self->legacy_keyboard); break;
    case PROP_PULL_HISTORY_ON_GROW: g_value_set_boolean (value, self->pull_history_on_grow); break;
    case PROP_FONT_DESC: g_value_take_boxed (value, pango_font_description_copy (self->font)); break;
    case PROP_ALLOW_CLIPBOARD_WRITE: g_value_set_boolean (value, self->allow_clipboard_write); break;
    case PROP_CURRENT_DIRECTORY_URI: g_value_set_string (value, self->current_directory_uri); break;
    case PROP_ENCODING: g_value_set_string (value, self->encoding); break;
    case PROP_WHEEL_SCROLL_LINES: g_value_set_uint (value, self->wheel_lines); break;
    case PROP_TOUCHPAD_SCROLL_SPEED: g_value_set_double (value, self->touchpad_speed); break;
    case PROP_OPTION_AS_ALT: g_value_set_enum (value, self->option_as_alt); break;
    case PROP_CONTEXT_MENU_MODEL: g_value_set_object (value, self->context_menu_model); break;
    case PROP_PADDING_X: g_value_set_uint (value, self->padding_x); break;
    case PROP_SCROLL_ON_KEYSTROKE: g_value_set_boolean (value, self->scroll_on_keystroke); break;
    case PROP_COPY_ON_SELECT: g_value_set_boolean (value, self->copy_on_select); break;
    case PROP_RIGHT_CLICK_PASTE: g_value_set_boolean (value, self->right_click_paste); break;
    case PROP_SCROLL_ON_OUTPUT: g_value_set_boolean (value, self->scroll_on_output); break;
    case PROP_BACKSPACE_BINDING: g_value_set_enum (value, self->backspace_binding); break;
    case PROP_DELETE_BINDING: g_value_set_enum (value, self->delete_binding); break;
    case PROP_PADDING_Y: g_value_set_uint (value, self->padding_y); break;
    case PROP_HADJUSTMENT: g_value_set_object (value, self->hadjustment); break;
    case PROP_VADJUSTMENT: g_value_set_object (value, self->vadjustment); break;
    case PROP_HSCROLL_POLICY: g_value_set_enum (value, self->hscroll_policy); break;
    case PROP_VSCROLL_POLICY: g_value_set_enum (value, self->vscroll_policy); break;
    default: G_OBJECT_WARN_INVALID_PROPERTY_ID (object, prop_id, pspec);
    }
}

static void
gtk_ghostty_terminal_set_property (GObject *object, guint prop_id, const GValue *value, GParamSpec *pspec)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (object);
  switch (prop_id)
    {
    case PROP_LEGACY_KEYBOARD: gtk_ghostty_terminal_set_legacy_keyboard (self, g_value_get_boolean (value)); break;
    case PROP_PULL_HISTORY_ON_GROW:
      gtk_ghostty_terminal_set_pull_history_on_grow (self, g_value_get_boolean (value));
      break;
    case PROP_FONT_DESC: gtk_ghostty_terminal_set_font_desc (self, g_value_get_boxed (value)); break;
    case PROP_ENCODING: gtk_ghostty_terminal_set_encoding (self, g_value_get_string (value)); break;
    case PROP_WHEEL_SCROLL_LINES: gtk_ghostty_terminal_set_wheel_scroll_lines (self, g_value_get_uint (value)); break;
    case PROP_TOUCHPAD_SCROLL_SPEED: gtk_ghostty_terminal_set_touchpad_scroll_speed (self, g_value_get_double (value)); break;
    case PROP_OPTION_AS_ALT: gtk_ghostty_terminal_set_option_as_alt (self, g_value_get_enum (value)); break;
    case PROP_CONTEXT_MENU_MODEL: gtk_ghostty_terminal_set_context_menu_model (self, g_value_get_object (value)); break;
    case PROP_PADDING_X: gtk_ghostty_terminal_set_padding (self, g_value_get_uint (value), self->padding_y); break;
    case PROP_SCROLL_ON_KEYSTROKE: gtk_ghostty_terminal_set_scroll_on_keystroke (self, g_value_get_boolean (value)); break;
    case PROP_COPY_ON_SELECT: gtk_ghostty_terminal_set_copy_on_select (self, g_value_get_boolean (value)); break;
    case PROP_RIGHT_CLICK_PASTE: gtk_ghostty_terminal_set_right_click_paste (self, g_value_get_boolean (value)); break;
    case PROP_SCROLL_ON_OUTPUT: gtk_ghostty_terminal_set_scroll_on_output (self, g_value_get_boolean (value)); break;
    case PROP_BACKSPACE_BINDING: gtk_ghostty_terminal_set_backspace_binding (self, g_value_get_enum (value)); break;
    case PROP_DELETE_BINDING: gtk_ghostty_terminal_set_delete_binding (self, g_value_get_enum (value)); break;
    case PROP_PADDING_Y: gtk_ghostty_terminal_set_padding (self, self->padding_x, g_value_get_uint (value)); break;
    case PROP_ALLOW_CLIPBOARD_WRITE:
      if (self->allow_clipboard_write != g_value_get_boolean (value))
        {
          self->allow_clipboard_write = g_value_get_boolean (value);
          g_object_notify_by_pspec (object, pspec);
        }
      break;
    case PROP_HADJUSTMENT: set_adjustment (self, &self->hadjustment, g_value_get_object (value), FALSE); break;
    case PROP_VADJUSTMENT: set_adjustment (self, &self->vadjustment, g_value_get_object (value), TRUE); break;
    case PROP_HSCROLL_POLICY: self->hscroll_policy = g_value_get_enum (value); break;
    case PROP_VSCROLL_POLICY: self->vscroll_policy = g_value_get_enum (value); break;
    default: G_OBJECT_WARN_INVALID_PROPERTY_ID (object, prop_id, pspec);
    }
}

static void
gtk_ghostty_terminal_realize (GtkWidget *widget)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  GTK_WIDGET_CLASS (gtk_ghostty_terminal_parent_class)->realize (widget);
  gtk_im_context_set_client_widget (self->im, widget);
}

static void
gtk_ghostty_terminal_unrealize (GtkWidget *widget)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (widget);
  /* Focus out first: GTK's Windows IME context removes its message filter
   * on focus out, not when it loses its client widget, so a terminal closed
   * while focused left the filter pointing at a freed context, and the
   * process crashed (0xC000041D) on a later window message. */
  gtk_im_context_focus_out (self->im);
  gtk_im_context_set_client_widget (self->im, NULL);
  GTK_WIDGET_CLASS (gtk_ghostty_terminal_parent_class)->unrealize (widget);
}

static void
gtk_ghostty_terminal_dispose (GObject *object)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (object);
  if (self->im != NULL)
    gtk_im_context_set_client_widget (self->im, NULL);
  g_clear_object (&self->im);
  g_clear_pointer (&self->context_menu, gtk_widget_unparent);
  g_clear_object (&self->context_menu_model);
  g_clear_handle_id (&self->animation_id, g_source_remove);
  g_clear_handle_id (&self->accessible_id, g_source_remove);
  stop_autoscroll (self);
  g_clear_pointer (&self->held_output, g_byte_array_unref);
  g_clear_handle_id (&self->selection_check_id, g_source_remove);
  g_clear_pointer (&self->selected_before, g_free);
  if (self->vadjustment != NULL)
    g_signal_handlers_disconnect_by_data (self->vadjustment, self);
  g_clear_object (&self->vadjustment);
  g_clear_object (&self->hadjustment);
  G_OBJECT_CLASS (gtk_ghostty_terminal_parent_class)->dispose (object);
}

static void
gtk_ghostty_terminal_finalize (GObject *object)
{
  GtkGhosttyTerminal *self = GTK_GHOSTTY_TERMINAL (object);
  g_clear_pointer (&self->row_cache, g_ptr_array_unref);
  gtk_ghostty_accessible_free (self->accessible);
  ghostty_render_state_row_cells_free (self->cells);
  ghostty_render_state_row_iterator_free (self->rows);
  if (self->images != NULL)
    ghostty_render_state_image_iterator_free (self->images);
  g_clear_pointer (&self->placements, g_array_unref);
  g_clear_pointer (&self->textures, g_hash_table_unref);
  ghostty_render_state_free (self->render_state);
  ghostty_key_encoder_free (self->key_encoder);
  ghostty_mouse_event_free (self->mouse_event);
  ghostty_mouse_encoder_free (self->mouse_encoder);
  ghostty_selection_gesture_event_free (self->gesture_press);
  ghostty_selection_gesture_event_free (self->gesture_drag);
  ghostty_selection_gesture_event_free (self->gesture_release);
  ghostty_selection_gesture_event_free (self->gesture_tick);
  ghostty_selection_gesture_free (self->gesture, self->terminal);
  ghostty_terminal_free (self->terminal);
  g_byte_array_unref (self->pending_reply);
  g_array_unref (self->pending_events);
  g_free (self->title);
  g_free (self->preedit);
  g_clear_pointer (&self->preedit_attrs, pango_attr_list_unref);
  g_clear_pointer (&self->search, g_regex_unref);
  g_clear_pointer (&self->plain_search, ghostty_search_free);
  g_clear_handle_id (&self->blink_source, g_source_remove);
  g_free (self->current_directory_uri);
  if (self->decoder != (GIConv) -1)
    g_iconv_close (self->decoder);
  if (self->encoder != (GIConv) -1)
    g_iconv_close (self->encoder);
  g_byte_array_unref (self->undecoded);
  g_free (self->encoding);
  g_array_unref (self->held_keys);
  g_clear_pointer (&self->font, pango_font_description_free);
  for (int bold = 0; bold < 2; bold++)
    for (int italic = 0; italic < 2; italic++)
      g_clear_pointer (&self->fonts[bold][italic], pango_font_description_free);
  g_clear_pointer (&self->grid_attrs, pango_attr_list_unref);
  G_OBJECT_CLASS (gtk_ghostty_terminal_parent_class)->finalize (object);
}

static void
gtk_ghostty_terminal_class_init (GtkGhosttyTerminalClass *klass)
{
  GObjectClass *object_class = G_OBJECT_CLASS (klass);
  GtkWidgetClass *widget_class = GTK_WIDGET_CLASS (klass);

  object_class->get_property = gtk_ghostty_terminal_get_property;
  object_class->set_property = gtk_ghostty_terminal_set_property;
  object_class->dispose = gtk_ghostty_terminal_dispose;
  object_class->finalize = gtk_ghostty_terminal_finalize;
  widget_class->measure = gtk_ghostty_terminal_measure;
  widget_class->map = gtk_ghostty_terminal_map;
  widget_class->size_allocate = gtk_ghostty_terminal_size_allocate;
  widget_class->snapshot = gtk_ghostty_terminal_snapshot;
  widget_class->realize = gtk_ghostty_terminal_realize;
  widget_class->unrealize = gtk_ghostty_terminal_unrealize;

  /**
   * GtkGhosttyTerminal:columns:
   *
   * Columns in the grid; set by the allocation, or by
   * [method@GtkGhostty.Terminal.set_grid_size] before there is one.
   */
  properties[PROP_COLUMNS] = g_param_spec_uint ("columns", NULL, NULL, 0, G_MAXUINT16, DEFAULT_COLUMNS,
                                                G_PARAM_READABLE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:rows:
   *
   * Visible rows in the grid.
   */
  properties[PROP_ROWS] = g_param_spec_uint ("rows", NULL, NULL, 0, G_MAXUINT16, DEFAULT_ROWS,
                                             G_PARAM_READABLE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:title:
   *
   * The window title the program set (OSC 0 or 2), `NULL` until it sets one.
   */
  properties[PROP_TITLE] = g_param_spec_string ("title", NULL, NULL, NULL,
                                                G_PARAM_READABLE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:progress-state:
   *
   * What the program last reported of its progress (OSC 9;4), for a bar on
   * a tab or in a task bar. It is the program's word: one that ends without
   * taking its report back leaves it standing, so an application may want
   * to drop it when the command ends or after a while without news.
   *
   * Since: 0.12.0
   */
  properties[PROP_PROGRESS_STATE] =
    g_param_spec_enum ("progress-state", NULL, NULL, GTK_GHOSTTY_TYPE_PROGRESS_STATE,
                       GTK_GHOSTTY_PROGRESS_STATE_NONE,
                       G_PARAM_READABLE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:progress:
   *
   * How far the program says it is, 0 to 100, or -1 if it did not say: see
   * [property@GtkGhostty.Terminal:progress-state], which changes with it.
   *
   * Since: 0.12.0
   */
  properties[PROP_PROGRESS] = g_param_spec_int ("progress", NULL, NULL, -1, 100, -1,
                                                G_PARAM_READABLE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:pointer-shape:
   *
   * The pointer the program asked for (OSC 22), by its CSS name, such as
   * `"pointer"` or `"crosshair"`; `"text"` if it asked for none. The
   * terminal shows it. An application that sets a pointer of its own for a
   * while, over a link for example, puts this one back afterwards.
   *
   * Since: 0.12.0
   */
  properties[PROP_POINTER_SHAPE] = g_param_spec_string ("pointer-shape", NULL, NULL, "text",
                                                        G_PARAM_READABLE | G_PARAM_STATIC_STRINGS
                                                        | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:legacy-keyboard:
   *
   * Encode keys with the legacy protocol even when the program asks for the
   * kitty keyboard protocol. For a channel that forwards the request but
   * cannot carry kitty keys: Windows ConPTY turns them into literal text.
   */
  properties[PROP_LEGACY_KEYBOARD] =
    g_param_spec_boolean ("legacy-keyboard", NULL, NULL, FALSE,
                          G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:pull-history-on-grow:
   *
   * When the grid gets taller, pull rows back from history (as xterm does).
   * Turn it off for a stream that repaints its own screen after a resize,
   * such as Windows ConPTY, where pulled rows would be painted over.
   */
  properties[PROP_PULL_HISTORY_ON_GROW] =
    g_param_spec_boolean ("pull-history-on-grow", NULL, NULL, TRUE,
                          G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:font-desc:
   *
   * The font (see [method@GtkGhostty.Terminal.set_font_desc]).
   */
  properties[PROP_FONT_DESC] =
    g_param_spec_boxed ("font-desc", NULL, NULL, PANGO_TYPE_FONT_DESCRIPTION,
                        G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:allow-clipboard-write:
   *
   * Whether programs may set the clipboard (OSC 52), as tmux and editors do
   * to copy over SSH. On by default, as in Ghostty and kitty. Programs can
   * never read the clipboard.
   *
   * Since: 0.2.0
   */
  properties[PROP_ALLOW_CLIPBOARD_WRITE] =
    g_param_spec_boolean ("allow-clipboard-write", NULL, NULL, TRUE,
                          G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:current-directory-uri:
   *
   * The working directory the shell last reported (see
   * [method@GtkGhostty.Terminal.get_current_directory_uri]), `NULL` until then.
   *
   * Since: 0.3.0
   */
  properties[PROP_CURRENT_DIRECTORY_URI] =
    g_param_spec_string ("current-directory-uri", NULL, NULL, NULL,
                         G_PARAM_READABLE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:encoding:
   *
   * The program's character encoding (see
   * [method@GtkGhostty.Terminal.set_encoding]), `NULL` for UTF-8.
   *
   * Since: 0.3.0
   */
  properties[PROP_ENCODING] =
    g_param_spec_string ("encoding", NULL, NULL, NULL,
                         G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:wheel-scroll-lines:
   *
   * History rows a mouse-wheel notch scrolls.
   *
   * Since: 0.3.0
   */
  properties[PROP_WHEEL_SCROLL_LINES] =
    g_param_spec_uint ("wheel-scroll-lines", NULL, NULL, 1, 20, 3,
                       G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:touchpad-scroll-speed:
   *
   * How far a touchpad scrolls: 1 as far as the finger moves, 2 twice that.
   * Also for other devices that scroll by pixels. The mouse wheel has
   * [property@GtkGhostty.Terminal:wheel-scroll-lines].
   *
   * Since: 0.12.0
   */
  properties[PROP_TOUCHPAD_SCROLL_SPEED] =
    g_param_spec_double ("touchpad-scroll-speed", NULL, NULL, 0.1, 10.0, 1.0,
                         G_PARAM_READWRITE | G_PARAM_EXPLICIT_NOTIFY | G_PARAM_STATIC_STRINGS);
  /**
   * GtkGhosttyTerminal:option-as-alt:
   *
   * What the macOS Option key means; see
   * [method@GtkGhostty.Terminal.set_option_as_alt].
   *
   * Since: 0.4.0
   */
  properties[PROP_OPTION_AS_ALT] =
    g_param_spec_enum ("option-as-alt", NULL, NULL, GTK_GHOSTTY_TYPE_OPTION_AS_ALT,
                       GTK_GHOSTTY_OPTION_AS_ALT_NEVER,
                       G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:context-menu-model:
   *
   * The menu a secondary click shows (or
   * [method@GtkGhostty.Terminal.popup_context_menu]), or `NULL` for none. Its
   * actions are looked up from the terminal up, as for any widget.
   * Programs that ask for mouse reports get the click instead, unless Shift
   * is held.
   *
   * Since: 0.9.0
   */
  properties[PROP_CONTEXT_MENU_MODEL] =
    g_param_spec_object ("context-menu-model", NULL, NULL, G_TYPE_MENU_MODEL,
                         G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:padding-x:
   *
   * Pixels between the grid and the left and right edges, filled with the
   * background color (Ghostty's window-padding-x). Space left over after
   * whole cells stays at the right.
   *
   * Since: 0.10.0
   */
  properties[PROP_PADDING_X] =
    g_param_spec_uint ("padding-x", NULL, NULL, 0, 200, 0,
                       G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:padding-y:
   *
   * Pixels between the grid and the top and bottom edges (Ghostty's
   * window-padding-y). Space left over after whole cells stays at the bottom.
   *
   * Since: 0.10.0
   */
  properties[PROP_PADDING_Y] =
    g_param_spec_uint ("padding-y", NULL, NULL, 0, 200, 0,
                       G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:scroll-on-keystroke:
   *
   * Typing scrolls back to the bottom. On by default.
   *
   * Since: 0.10.0
   */
  properties[PROP_SCROLL_ON_KEYSTROKE] =
    g_param_spec_boolean ("scroll-on-keystroke", NULL, NULL, TRUE,
                          G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:scroll-on-output:
   *
   * New output scrolls back to the bottom. Off by default: a view scrolled
   * back stays where it is.
   *
   * Since: 0.10.0
   */
  properties[PROP_SCROLL_ON_OUTPUT] =
    g_param_spec_boolean ("scroll-on-output", NULL, NULL, FALSE,
                          G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);

  /**
   * GtkGhosttyTerminal:copy-on-select:
   *
   * Whether text selected with the mouse goes to the clipboard as well.
   * The primary selection gets it in any case.
   *
   * Since: 0.10.0
   */
  properties[PROP_COPY_ON_SELECT] =
    g_param_spec_boolean ("copy-on-select", NULL, NULL, FALSE,
                          G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);

  /**
   * GtkGhosttyTerminal:right-click-paste:
   *
   * Whether a secondary click pastes the clipboard. With Shift held it
   * opens the context menu instead, if there is one.
   *
   * Since: 0.10.0
   */
  properties[PROP_RIGHT_CLICK_PASTE] =
    g_param_spec_boolean ("right-click-paste", NULL, NULL, FALSE,
                          G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:backspace-binding:
   *
   * What the Backspace key sends.
   *
   * Since: 0.10.0
   */
  properties[PROP_BACKSPACE_BINDING] =
    g_param_spec_enum ("backspace-binding", NULL, NULL, GTK_GHOSTTY_TYPE_ERASE_BINDING, GTK_GHOSTTY_ERASE_AUTO,
                       G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  /**
   * GtkGhosttyTerminal:delete-binding:
   *
   * What the Delete key sends.
   *
   * Since: 0.10.0
   */
  properties[PROP_DELETE_BINDING] =
    g_param_spec_enum ("delete-binding", NULL, NULL, GTK_GHOSTTY_TYPE_ERASE_BINDING, GTK_GHOSTTY_ERASE_AUTO,
                       G_PARAM_READWRITE | G_PARAM_STATIC_STRINGS | G_PARAM_EXPLICIT_NOTIFY);
  g_object_class_install_properties (object_class, N_PROPS, properties);
  g_object_class_override_property (object_class, PROP_HADJUSTMENT, "hadjustment");
  g_object_class_override_property (object_class, PROP_VADJUSTMENT, "vadjustment");
  g_object_class_override_property (object_class, PROP_HSCROLL_POLICY, "hscroll-policy");
  g_object_class_override_property (object_class, PROP_VSCROLL_POLICY, "vscroll-policy");

  /**
   * GtkGhosttyTerminal::input:
   * @self: the terminal
   * @data: bytes to write to the program (keys, committed text, paste, focus)
   *
   * Emitted for what the user does: write `data` to the program (its pty, or
   * the remote end of a connection). See also [signal@GtkGhostty.Terminal::reply].
   */
  signals[SIGNAL_INPUT] = g_signal_new ("input", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST,
                                        0, NULL, NULL, NULL, G_TYPE_NONE, 1, G_TYPE_BYTES);
  /**
   * GtkGhosttyTerminal::reply:
   * @self: the terminal
   * @data: the terminal's answers to the program's queries (DA, DSR, ...)
   *
   * Write these to the program like input. Emitted after the fed bytes are
   * processed, never from inside libghostty-vt.
   */
  signals[SIGNAL_REPLY] = g_signal_new ("reply", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST,
                                        0, NULL, NULL, NULL, G_TYPE_NONE, 1, G_TYPE_BYTES);
  /**
   * GtkGhosttyTerminal::size-changed:
   * @self: the terminal
   * @columns: new number of columns
   * @rows: new number of rows
   * @cell_width: cell width in pixels
   * @cell_height: cell height in pixels
   *
   * Tell the program's PTY (TIOCSWINSZ, ResizePseudoConsole, ssh window-change).
   */
  signals[SIGNAL_SIZE_CHANGED] = g_signal_new ("size-changed", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST,
                                               0, NULL, NULL, NULL, G_TYPE_NONE, 4,
                                               G_TYPE_UINT, G_TYPE_UINT, G_TYPE_UINT, G_TYPE_UINT);
  /**
   * GtkGhosttyTerminal::bell:
   * @self: the terminal
   *
   * The program rang the bell (BEL).
   */
  signals[SIGNAL_BELL] = g_signal_new ("bell", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST,
                                       0, NULL, NULL, NULL, G_TYPE_NONE, 0);
  /**
   * GtkGhosttyTerminal::contents-changed:
   * @self: the terminal
   *
   * Emitted after fed output was processed.
   */
  signals[SIGNAL_CONTENTS_CHANGED] = g_signal_new ("contents-changed", G_TYPE_FROM_CLASS (klass),
                                                   G_SIGNAL_RUN_LAST, 0, NULL, NULL, NULL, G_TYPE_NONE, 0);
  /**
   * GtkGhosttyTerminal::selection-changed:
   * @self: the terminal
   *
   * The selection changed, including while it is dragged out and when a
   * search selects a hit.
   */
  signals[SIGNAL_SELECTION_CHANGED] = g_signal_new ("selection-changed", G_TYPE_FROM_CLASS (klass),
                                                    G_SIGNAL_RUN_LAST, 0, NULL, NULL, NULL, G_TYPE_NONE, 0);
  /**
   * GtkGhosttyTerminal::shell-prompt:
   * @self: the terminal
   *
   * The shell started a new prompt (OSC 133;A, from shell integration).
   *
   * Since: 0.8.0
   */
  signals[SIGNAL_SHELL_PROMPT] = g_signal_new ("shell-prompt", G_TYPE_FROM_CLASS (klass),
                                               G_SIGNAL_RUN_LAST, 0, NULL, NULL, NULL, G_TYPE_NONE, 0);
  /**
   * GtkGhosttyTerminal::command-started:
   * @self: the terminal
   * @command: (nullable): the command line, if the shell sent it
   *
   * The shell started running a command (OSC 133;C).
   *
   * Since: 0.8.0
   */
  signals[SIGNAL_COMMAND_STARTED] = g_signal_new ("command-started", G_TYPE_FROM_CLASS (klass),
                                                  G_SIGNAL_RUN_LAST, 0, NULL, NULL, NULL,
                                                  G_TYPE_NONE, 1, G_TYPE_STRING);
  /**
   * GtkGhosttyTerminal::command-finished:
   * @self: the terminal
   * @has_exit_code: whether the shell reported the exit code
   * @exit_code: the command's exit code (can be negative on Windows)
   *
   * A command the shell ran has finished (OSC 133;D).
   *
   * Since: 0.8.0
   */
  signals[SIGNAL_COMMAND_FINISHED] = g_signal_new ("command-finished", G_TYPE_FROM_CLASS (klass),
                                                   G_SIGNAL_RUN_LAST, 0, NULL, NULL, NULL,
                                                   G_TYPE_NONE, 2, G_TYPE_BOOLEAN, G_TYPE_INT);
  /**
   * GtkGhosttyTerminal::notification:
   * @self: the terminal
   * @title: (nullable): the title, if the program gave one
   * @body: (nullable): the text
   *
   * The program asked for a desktop notification (OSC 9 or OSC 777). The
   * text is the program's: untrusted, not markup, and a notification
   * should say which terminal it came from.
   *
   * Since: 0.8.0
   */
  signals[SIGNAL_NOTIFICATION] = g_signal_new ("notification", G_TYPE_FROM_CLASS (klass),
                                               G_SIGNAL_RUN_LAST, 0, NULL, NULL, NULL,
                                               G_TYPE_NONE, 2, G_TYPE_STRING, G_TYPE_STRING);
  /**
   * GtkGhosttyTerminal::setup-context-menu:
   * @self: the terminal
   * @x: where the menu opens, in the terminal's coordinates
   * @y: likewise
   *
   * Emitted just before the context menu opens, so the host can enable or
   * hide items for that spot ([method@GtkGhostty.Terminal.hyperlink_at] tells
   * whether there is a link under it).
   *
   * Since: 0.9.0
   */
  signals[SIGNAL_SETUP_CONTEXT_MENU] = g_signal_new ("setup-context-menu", G_TYPE_FROM_CLASS (klass),
                                                     G_SIGNAL_RUN_LAST, 0, NULL, NULL, NULL,
                                                     G_TYPE_NONE, 2, G_TYPE_DOUBLE, G_TYPE_DOUBLE);
  /**
   * GtkGhosttyTerminal::unsafe-paste:
   * @self: the terminal
   * @text: what is about to be pasted
   *
   * Emitted when the user pastes text (a middle or right click, or
   * [method@GtkGhostty.Terminal.paste_clipboard]) that could run commands by
   * itself: it has line breaks, and the program did not ask for pastes to be
   * marked as such, or it tries to end that mark. A host that wants to ask
   * first returns `TRUE` and, once the user agrees, calls
   * [method@GtkGhostty.Terminal.paste_text].
   *
   * Returns: `TRUE` to stop the paste, `FALSE` to let it through
   *
   * Since: 0.10.0
   */
  signals[SIGNAL_UNSAFE_PASTE] = g_signal_new ("unsafe-paste", G_TYPE_FROM_CLASS (klass),
                                               G_SIGNAL_RUN_LAST, 0,
                                               g_signal_accumulator_true_handled, NULL, NULL,
                                               G_TYPE_BOOLEAN, 1, G_TYPE_STRING);

  /**
   * GtkGhosttyTerminal::select-word:
   * @self: the terminal
   * @x: widget x of the pointer
   * @y: widget y of the pointer
   *
   * A double click is about to select the word under the pointer. An application that knows better what
   * belongs together there, a link for example, selects it with [method@GtkGhostty.Terminal.select_rows]
   * and returns `TRUE`.
   *
   * Returns: `TRUE` if the application selected something itself
   *
   * Since: 0.13.0
   */
  signals[SIGNAL_SELECT_WORD] = g_signal_new ("select-word", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST, 0,
                                              g_signal_accumulator_true_handled, NULL, NULL,
                                              G_TYPE_BOOLEAN, 2, G_TYPE_DOUBLE, G_TYPE_DOUBLE);

  /* Process-wide: PNG images for every terminal. */
  ghostty_sys_set (GHOSTTY_SYS_OPT_DECODE_PNG, (const void *) decode_png);
  ghostty_sys_set (GHOSTTY_SYS_OPT_LOG, (const void *) log_message);
  gtk_widget_class_set_css_name (widget_class, "ghostty-terminal");
  gtk_widget_class_set_accessible_role (widget_class, GTK_ACCESSIBLE_ROLE_TERMINAL);
}

static void
gtk_ghostty_terminal_init (GtkGhosttyTerminal *self)
{
  GtkEventController *keys, *focus, *motion, *scroll;
  GtkGesture *click;
  size_t max_bytes = SIZE_MAX, max_lines = DEFAULT_SCROLLBACK_LINES;

  self->columns = DEFAULT_COLUMNS;
  self->n_rows = DEFAULT_ROWS;
  self->scroll_on_keystroke = TRUE;
  self->natural_columns = DEFAULT_COLUMNS;
  self->natural_rows = DEFAULT_ROWS;
  self->hover_row = -1;
  self->hover_rows = 1;
  self->dark = TRUE;
  self->report_column = self->report_row = G_MAXUINT;
  self->pull_history_on_grow = TRUE;
  self->progress = -1;
  self->pointer_shape = GHOSTTY_MOUSE_SHAPE_TEXT;
  self->font_scale = 1.0;
  self->allow_clipboard_write = TRUE;
  self->wheel_lines = 3;
  self->touchpad_speed = 1.0;
  self->decoder = self->encoder = (GIConv) -1;
  self->undecoded = g_byte_array_new ();
  self->held_keys = g_array_new (FALSE, FALSE, sizeof (guint));
  self->search_row = self->search_column = -1;
  self->pending_reply = g_byte_array_new ();
  self->pending_events = g_array_new (FALSE, FALSE, sizeof (PendingEvent));
  g_array_set_clear_func (self->pending_events, pending_event_clear);
  self->row_cache = g_ptr_array_new_with_free_func (row_free);
  self->accessible = gtk_ghostty_accessible_new ();
  self->font = pango_font_description_from_string (DEFAULT_FONT);

  if (ghostty_terminal_new (NULL, &self->terminal, self->columns, self->n_rows) != GHOSTTY_SUCCESS)
    g_error ("ghostty_terminal_new failed");
  ghostty_render_state_new (NULL, &self->render_state);
  ghostty_render_state_row_iterator_new (NULL, &self->rows);
  if (ghostty_render_state_image_iterator_new (NULL, &self->images) != GHOSTTY_SUCCESS)
    self->images = NULL;
  self->placements = g_array_new (FALSE, TRUE, sizeof (ImagePlacement));
  self->textures = g_hash_table_new_full (NULL, NULL, NULL, cached_image_free);
  {
    /* Kitty graphics: images sent inline, or through a temporary file or
     * shared memory (faster for big ones, used by local programs). Reading
     * any file a program names stays off: something running over SSH must
     * not get local files shown. */
    /* The temporary file medium takes the directory such files may be in
     * (a GhosttyString, copied), not a switch: passing a bool* there made
     * libghostty-vt read a string at address 0x1 (a crash on macOS). */
    const char *tmp = g_get_tmp_dir ();
    GhosttyString tmp_dir = { (const uint8_t *) tmp, strlen (tmp) };
    bool on = true;
    ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_KITTY_IMAGE_MEDIUM_TEMP_FILE, &tmp_dir);
    ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_KITTY_IMAGE_MEDIUM_SHARED_MEM, &on);
  }
  {
    /* Register the renderer's fallback colours as the terminal's defaults,
     * so colour queries are answered from the start. */
    GhosttyRenderStateColors colors = GHOSTTY_INIT_SIZED (GhosttyRenderStateColors);
    ghostty_render_state_update (self->render_state, self->terminal);
    ghostty_render_state_get (self->render_state, GHOSTTY_RENDER_STATE_DATA_COLORS, &colors);
    self->builtin_fg = colors.foreground;
    self->builtin_bg = colors.background;
    ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_FOREGROUND, &self->builtin_fg);
    ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_BACKGROUND, &self->builtin_bg);
  }
  ghostty_render_state_row_cells_new (NULL, &self->cells);
  ghostty_key_encoder_new (NULL, &self->key_encoder);
  ghostty_mouse_encoder_new (NULL, &self->mouse_encoder);
  ghostty_mouse_event_new (NULL, &self->mouse_event);
  ghostty_selection_gesture_new (NULL, &self->gesture);
  ghostty_selection_gesture_event_new (NULL, &self->gesture_press, GHOSTTY_SELECTION_GESTURE_EVENT_TYPE_PRESS);
  ghostty_selection_gesture_event_new (NULL, &self->gesture_drag, GHOSTTY_SELECTION_GESTURE_EVENT_TYPE_DRAG);
  ghostty_selection_gesture_event_new (NULL, &self->gesture_release, GHOSTTY_SELECTION_GESTURE_EVENT_TYPE_RELEASE);
  ghostty_selection_gesture_event_new (NULL, &self->gesture_tick, GHOSTTY_SELECTION_GESTURE_EVENT_TYPE_AUTOSCROLL_TICK);

  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_USERDATA, self);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_WRITE_PTY, (const void *) on_write_pty);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_BELL, (const void *) on_bell);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_TITLE_CHANGED, (const void *) on_title_changed);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_DEVICE_ATTRIBUTES, (const void *) on_device_attributes);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_SIZE, (const void *) on_size);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_XTVERSION, (const void *) on_xtversion);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_COLOR_SCHEME, (const void *) on_color_scheme);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_CLIPBOARD_WRITE, (const void *) on_clipboard_write);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_PWD_CHANGED, (const void *) on_pwd_changed);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_SEMANTIC_PROMPT, (const void *) on_semantic_prompt);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_DESKTOP_NOTIFICATION,
                        (const void *) on_desktop_notification);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_PROGRESS_REPORT, (const void *) on_progress_report);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_RESET, (const void *) on_program_reset);
  /* The byte limit defaults to one page (~10 KB): let the line limit decide. */
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_SCROLLBACK_MAX_BYTES, &max_bytes);
  ghostty_terminal_set (self->terminal, GHOSTTY_TERMINAL_OPT_SCROLLBACK_MAX_LINES, &max_lines);

  gtk_widget_set_focusable (GTK_WIDGET (self), TRUE);

  /* The client widget is set on realize: the Windows IME module asks for the
   * widget's native surface, which does not exist before then. */
  self->im = gtk_im_multicontext_new ();
  g_signal_connect (self->im, "commit", G_CALLBACK (on_im_commit), self);
  g_signal_connect (self->im, "preedit-changed", G_CALLBACK (on_preedit_changed), self);
  g_signal_connect (self->im, "preedit-end", G_CALLBACK (on_preedit_changed), self);

  keys = gtk_event_controller_key_new ();
  /* The input method is fed from the handlers (filter_through_im), not by
   * the controller, which would let it swallow plain characters. */
  g_signal_connect (keys, "key-pressed", G_CALLBACK (on_key_pressed), self);
  g_signal_connect (keys, "key-released", G_CALLBACK (on_key_released), self);
  gtk_widget_add_controller (GTK_WIDGET (self), keys);

  focus = gtk_event_controller_focus_new ();
  g_signal_connect (focus, "enter", G_CALLBACK (on_focus_enter), self);
  g_signal_connect (focus, "leave", G_CALLBACK (on_focus_leave), self);
  gtk_widget_add_controller (GTK_WIDGET (self), focus);

  click = gtk_gesture_click_new ();
  gtk_gesture_single_set_button (GTK_GESTURE_SINGLE (click), 0);  /* every button */
  g_signal_connect (click, "pressed", G_CALLBACK (on_pressed), self);
  g_signal_connect (click, "released", G_CALLBACK (on_released), self);
  g_signal_connect (click, "cancel", G_CALLBACK (on_click_cancel), self);
  gtk_widget_add_controller (GTK_WIDGET (self), GTK_EVENT_CONTROLLER (click));

  motion = gtk_event_controller_motion_new ();
  g_signal_connect (motion, "motion", G_CALLBACK (on_motion), self);
  gtk_widget_add_controller (GTK_WIDGET (self), motion);

  scroll = gtk_event_controller_scroll_new (GTK_EVENT_CONTROLLER_SCROLL_BOTH_AXES);
  g_signal_connect (scroll, "scroll", G_CALLBACK (on_scroll), self);
  gtk_widget_add_controller (GTK_WIDGET (self), scroll);

  gtk_widget_set_cursor_from_name (GTK_WIDGET (self), "text");
}
