/* SPDX-License-Identifier: LGPL-2.1-or-later
 * Copyright 2026 mFat <newmfat@gmail.com> and the gtkghostty contributors
 */
/* GtkGhosttyPty: a program on a pseudo terminal, for GtkGhosttyTerminal.
 *
 * Ported from SSH Pilot's sshpilot/local_shell_pty.py (process model) and
 * sshpilot/platform/windows/conpty.py (ConPTY), relicensed by their author
 * for gtkghostty under LGPL-2.1-or-later; see NOTICE.
 *
 * POSIX: the child becomes a session leader with the PTY slave as its
 * controlling terminal. The master is read from a GLib fd watch and written
 * without blocking, from a queue, so a program that stops reading cannot
 * freeze the window.
 *
 * Windows: Microsoft's "Creating a Pseudoconsole session" recipe. The three
 * pseudo-console calls come from a bundled conpty.dll (which starts the
 * OpenConsole.exe beside it) when one is found, else from kernel32. Output
 * is read on a thread and input written on another, from the same kind of
 * queue. ClosePseudoConsole on Windows 10 waits for conhost,
 * which waits until its last frame is written to the output pipe, so the
 * console is closed on its own thread while the reader keeps draining.
 *
 * Either way "exited" is emitted once, after the last output.
 */

/* posix_openpt, grantpt, unlockpt, ptsname, setsid, kill: hidden by strict C11. */
#ifndef _WIN32
# define _XOPEN_SOURCE 700
# define _DEFAULT_SOURCE 1
# define _DARWIN_C_SOURCE 1
#endif

#include "gtk-ghostty-pty.h"

#include <string.h>

#ifdef G_OS_WIN32
# include <windows.h>
#else
# include <errno.h>
# include <fcntl.h>
# include <signal.h>
# include <stdlib.h>
# include <sys/ioctl.h>
# include <sys/types.h>
# include <termios.h>
# include <unistd.h>
# include <glib-unix.h>
extern char **environ;
#endif

#define READ_SIZE (64 * 1024)
#define CHUNK_SIZE (64 * 1024)
/* With this much input waiting, more is refused. A write that starts below
 * it is taken whole, so one large paste is never cut or turned away. */
#define INPUT_LIMIT (16 * 1024 * 1024)
/* The most written before the main loop gets a turn (POSIX). */
#define FLUSH_MAX (1024 * 1024)
/* Output is read as it comes, until reading took this long; then drawing has
 * its turn first (POSIX). Else a program that prints without a pause would
 * keep the window from being drawn. */
#define READ_TURN_US (8 * 1000)
#define YIELD_PRIORITY (GDK_PRIORITY_REDRAW + 10)
/* The longest output waits for drawing: a window that is always being drawn
 * must not keep it out. */
#define YIELD_MAX_MS 50
/* The most read once the program has ended: more than the kernel holds back,
 * and an end to it when a job left behind goes on printing. */
#define LAST_OUTPUT_MAX (256 * 1024)

enum
{
  SIGNAL_OUTPUT,
  SIGNAL_EXITED,
  SIGNAL_WRITABLE,
  N_SIGNALS
};

static guint signals[N_SIGNALS];

#ifdef G_OS_WIN32
typedef struct _Io Io;
#endif

/* Input the program has not taken yet, in chunks: taking some off the front
 * never moves the rest. */
typedef struct
{
  gsize start, end;        /* the unwritten part of data */
  guint8 data[CHUNK_SIZE];
} Chunk;

typedef struct
{
  GQueue chunks;
  gsize length;
  gboolean refused;        /* a write was turned away: say when there is room */
} InputQueue;

static gboolean
input_queue_push (InputQueue *queue, const guint8 *data, gsize length)
{
  if (queue->length >= INPUT_LIMIT)
    {
      queue->refused = TRUE;
      return FALSE;
    }
  while (length > 0)
    {
      Chunk *chunk = g_queue_peek_tail (&queue->chunks);
      gsize n;
      if (chunk == NULL || chunk->end == CHUNK_SIZE)
        {
          chunk = g_new (Chunk, 1);
          chunk->start = chunk->end = 0;
          g_queue_push_tail (&queue->chunks, chunk);
        }
      n = MIN (length, CHUNK_SIZE - chunk->end);
      memcpy (chunk->data + chunk->end, data, n);
      chunk->end += n;
      queue->length += n;
      data += n;
      length -= n;
    }
  return TRUE;
}

/* The next bytes to write, or NULL. They stay where they are until consumed,
 * also when more is pushed. */
static const guint8 *
input_queue_peek (InputQueue *queue, gsize *length)
{
  Chunk *chunk = g_queue_peek_head (&queue->chunks);
  if (chunk == NULL)
    return NULL;
  *length = chunk->end - chunk->start;
  return chunk->data + chunk->start;
}

static void
input_queue_consume (InputQueue *queue, gsize length)
{
  Chunk *chunk = g_queue_peek_head (&queue->chunks);
  chunk->start += length;
  queue->length -= length;
  if (chunk->start == chunk->end)
    g_free (g_queue_pop_head (&queue->chunks));
}

static void
input_queue_clear (InputQueue *queue)
{
  g_queue_clear_full (&queue->chunks, g_free);
  queue->length = 0;
  queue->refused = FALSE;
}

/* TRUE once after a refused write, when half the room is free again. */
static gboolean
input_queue_has_room_again (InputQueue *queue)
{
  if (!queue->refused || queue->length > INPUT_LIMIT / 2)
    return FALSE;
  queue->refused = FALSE;
  return TRUE;
}

struct _GtkGhosttyPty
{
  GObject parent_instance;

  int pid;
  GtkGhosttyTerminal *terminal;    /* the attached one, weak */
  guint cell_width, cell_height;   /* from the attached terminal, for the pixel size */
  gboolean exit_seen;      /* the process ended */
  gboolean eof;            /* the last output was read */
  gboolean exited_emitted;
  gboolean input_lost;     /* the attached terminal's input was refused, and that was logged */
  int status;

#ifdef G_OS_WIN32
  Io *io;
#else
  int master;
  guint read_source;
  guint yield_source;      /* reading waits for drawing until then, at most */
  gint64 read_time;        /* spent reading since drawing last had its turn */
  guint write_source;
  guint child_source;
  InputQueue input;
#endif
};

/**
 * GtkGhosttyPty:
 *
 * A program on a pseudo terminal, for a [class@GtkGhostty.Terminal].
 *
 * Start it with [func@GtkGhostty.Pty.spawn] and show it with
 * [method@GtkGhostty.Pty.attach]. Keep a reference for as long as it should
 * run: dropping the last one ends the program.
 */
G_DEFINE_FINAL_TYPE (GtkGhosttyPty, gtk_ghostty_pty, G_TYPE_OBJECT)

#ifndef G_OS_WIN32
/* POSIX only: the Windows reader thread hands its output over as GBytes. */
static void
emit_output (GtkGhosttyPty *self, const guint8 *data, gsize length)
{
  GBytes *bytes = g_bytes_new (data, length);
  g_signal_emit (self, signals[SIGNAL_OUTPUT], 0, bytes);
  g_bytes_unref (bytes);
}
#endif

static void
maybe_emit_exited (GtkGhosttyPty *self)
{
  if (self->exited_emitted || !self->exit_seen || !self->eof)
    return;
  self->exited_emitted = TRUE;
  g_signal_emit (self, signals[SIGNAL_EXITED], 0, self->status);
}

static void
emit_writable (GtkGhosttyPty *self)
{
  self->input_lost = FALSE;
  g_signal_emit (self, signals[SIGNAL_WRITABLE], 0);
}

/* ================================================================ POSIX */
#ifndef G_OS_WIN32

static void
posix_close_master (GtkGhosttyPty *self)
{
  g_clear_handle_id (&self->read_source, g_source_remove);
  g_clear_handle_id (&self->yield_source, g_source_remove);
  g_clear_handle_id (&self->write_source, g_source_remove);
  if (self->master >= 0)
    {
      close (self->master);
      self->master = -1;
    }
  input_queue_clear (&self->input);
}

/* Read what is there, for @turn_us or up to @max bytes; FALSE once the output
 * has ended. The caller holds a reference: a handler may drop the pty. */
static gboolean
posix_drain (GtkGhosttyPty *self, gint64 turn_us, gsize max)
{
  guint8 buf[READ_SIZE];
  gint64 end = g_get_monotonic_time () + turn_us;
  gsize total = 0;
  while (self->master >= 0)
    {
      ssize_t n = read (self->master, buf, sizeof buf);
      if (n > 0)
        {
          emit_output (self, buf, (gsize) n);
          total += (gsize) n;
          if (total >= max || g_get_monotonic_time () >= end)
            return TRUE;
          continue;
        }
      if (n < 0 && errno == EINTR)
        continue;
      if (n < 0 && errno == EAGAIN)
        return TRUE;
      /* 0, or EIO once the slave side is gone (Linux). */
      return FALSE;
    }
  return FALSE;
}

/* The program has ended. The slave may stay open in a background job: take
 * what is buffered and finish, rather than wait for an EOF that may never
 * come. */
static void
posix_finish (GtkGhosttyPty *self)
{
  g_object_ref (self);
  self->exit_seen = TRUE;
  if (!self->eof)
    {
      posix_drain (self, G_USEC_PER_SEC, LAST_OUTPUT_MAX);
      self->eof = TRUE;
      posix_close_master (self);
    }
  maybe_emit_exited (self);
  g_object_unref (self);
}

static void
set_read_priority (GtkGhosttyPty *self, int priority)
{
  GSource *source = self->read_source != 0 ? g_main_context_find_source_by_id (NULL, self->read_source) : NULL;
  if (source != NULL)
    g_source_set_priority (source, priority);
}

static gboolean
on_yield_over (gpointer data)
{
  GtkGhosttyPty *self = data;
  self->yield_source = 0;
  self->read_time = 0;
  set_read_priority (self, G_PRIORITY_DEFAULT);
  return G_SOURCE_REMOVE;
}

static gboolean
on_master_readable (int fd, GIOCondition condition, gpointer data)
{
  GtkGhosttyPty *self = g_object_ref (data);
  gint64 start = g_get_monotonic_time ();
  gboolean more;
  if (self->yield_source != 0)
    {
      /* Read at the lower priority: what is to be drawn has been. */
      g_clear_handle_id (&self->yield_source, g_source_remove);
      on_yield_over (self);
    }
  more = posix_drain (self, READ_TURN_US - self->read_time, G_MAXSIZE);
  self->read_time += g_get_monotonic_time () - start;
  if (more && self->read_source != 0 && self->read_time >= READ_TURN_US)
    {
      set_read_priority (self, YIELD_PRIORITY);
      self->yield_source = g_timeout_add (YIELD_MAX_MS, on_yield_over, self);
    }
  if (!more && self->read_source != 0)
    {
      self->read_source = 0;
      self->eof = TRUE;
      maybe_emit_exited (self);
    }
  g_object_unref (self);
  return more ? G_SOURCE_CONTINUE : G_SOURCE_REMOVE;
}

static void posix_flush (GtkGhosttyPty *self);
static void emit_writable (GtkGhosttyPty *self);

static gboolean
on_master_writable (int fd, GIOCondition condition, gpointer data)
{
  GtkGhosttyPty *self = data;
  self->write_source = 0;
  posix_flush (self);
  if (input_queue_has_room_again (&self->input))
    emit_writable (self);  /* last: a handler may drop the pty */
  return G_SOURCE_REMOVE;
}

static void
posix_flush (GtkGhosttyPty *self)
{
  const guint8 *data;
  gsize length, written = 0;
  while (self->master >= 0 && (data = input_queue_peek (&self->input, &length)) != NULL)
    {
      ssize_t n = written < FLUSH_MAX ? write (self->master, data, length) : -1;
      if (n > 0)
        {
          input_queue_consume (&self->input, (gsize) n);
          written += (gsize) n;
          continue;
        }
      if (written < FLUSH_MAX && n < 0 && errno == EINTR)
        continue;
      if (written >= FLUSH_MAX || (n < 0 && errno == EAGAIN))
        {
          if (self->write_source == 0)
            self->write_source = g_unix_fd_add (self->master, G_IO_OUT, on_master_writable, self);
          return;
        }
      input_queue_clear (&self->input);  /* the program is gone */
      return;
    }
}

/* After disposal nothing is left to report to; the child must still be
 * reaped or it stays a zombie until the application exits. */
static void
reap_only (GPid pid, int wait_status, gpointer data)
{
  (void) wait_status;
  (void) data;
  g_spawn_close_pid (pid);
}

static void
on_child_exited (GPid pid, int wait_status, gpointer data)
{
  GtkGhosttyPty *self = data;
  self->child_source = 0;
  g_spawn_close_pid (pid);
  if (WIFEXITED (wait_status))
    self->status = WEXITSTATUS (wait_status);
  else if (WIFSIGNALED (wait_status))
    self->status = 128 + WTERMSIG (wait_status);
  posix_finish (self);
}

static void
posix_set_size (int fd, guint columns, guint rows, guint cell_width, guint cell_height)
{
  struct winsize size = { 0 };
  size.ws_col = (unsigned short) CLAMP (columns, 1, G_MAXUINT16);
  size.ws_row = (unsigned short) CLAMP (rows, 1, G_MAXUINT16);
  /* The size in pixels too: image tools (kitten icat, chafa...) ask for it. */
  size.ws_xpixel = (unsigned short) MIN ((guint64) columns * cell_width, G_MAXUINT16);
  size.ws_ypixel = (unsigned short) MIN ((guint64) rows * cell_height, G_MAXUINT16);
  ioctl (fd, TIOCSWINSZ, &size);
}

static gboolean
posix_spawn_pty (GtkGhosttyPty *self, const char * const *argv, const char * const *envp,
                 const char *cwd, guint columns, guint rows, GError **error)
{
  int master, slave;
  char *slave_name;
  pid_t pid;
  char **child_argv, **child_envp;
  int ready[2];
  sigset_t no_signals;

  master = posix_openpt (O_RDWR | O_NOCTTY);
  if (master < 0 || grantpt (master) != 0 || unlockpt (master) != 0)
    {
      int saved = errno;
      if (master >= 0)
        close (master);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved), "Could not open a pseudo terminal: %s",
                   g_strerror (saved));
      return FALSE;
    }
  slave_name = g_strdup (ptsname (master));
  /* Open the terminal side here, before setting its size: BSD kernels
   * (macOS among them) reset the window size to 0x0 on its first open, so
   * a size set before the child opened it was lost and the program started
   * at 0x0 (as forkpty does it). */
  slave = open (slave_name, O_RDWR | O_NOCTTY | O_CLOEXEC);
  g_free (slave_name);
  if (slave < 0)
    {
      int saved = errno;
      close (master);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved), "Could not open a pseudo terminal: %s",
                   g_strerror (saved));
      return FALSE;
    }
  posix_set_size (master, columns, rows, 0, 0);
  /* Everything the child needs is made before fork: between fork and exec
   * only async-signal-safe calls are allowed in a GTK process. */
  child_argv = g_strdupv ((char **) argv);
  child_envp = envp != NULL ? g_strdupv ((char **) envp) : NULL;

  /* The child says when it leads its own session: until then its process
   * group does not exist, and terminate()'s SIGHUP to it would be lost.
   * One byte rather than EOF on exec, so a copy of the write end that
   * another thread's fork inherited cannot keep the parent waiting. */
  if (pipe (ready) != 0)
    ready[0] = ready[1] = -1;
  else
    {
      fcntl (ready[0], F_SETFD, FD_CLOEXEC);
      fcntl (ready[1], F_SETFD, FD_CLOEXEC);
    }

  pid = fork ();
  if (pid < 0)
    {
      int saved = errno;
      close (master);
      close (slave);
      if (ready[0] >= 0)
        {
          close (ready[0]);
          close (ready[1]);
        }
      g_strfreev (child_argv);
      g_strfreev (child_envp);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved), "fork failed: %s", g_strerror (saved));
      return FALSE;
    }
  if (pid == 0)
    {
      setsid ();
      if (ready[1] >= 0)
        {
          (void) !write (ready[1], "", 1);
          close (ready[1]);
          close (ready[0]);
        }
      if (ioctl (slave, TIOCSCTTY, 0) != 0)  /* make it the session's terminal */
        _exit (127);
      /* Before the terminal takes 0 to 2: in an application that closed one
       * of those, the master may have that number. */
      close (master);
      if (dup2 (slave, 0) < 0 || dup2 (slave, 1) < 0 || dup2 (slave, 2) < 0)
        _exit (127);
      if (slave > 2)
        close (slave);
      else
        fcntl (slave, F_SETFD, 0);  /* dup2 onto itself keeps O_CLOEXEC */
      if (cwd != NULL && chdir (cwd) != 0)
        _exit (127);
      if (child_envp != NULL)
        environ = child_envp;
      /* Ignored and blocked signals survive exec: an application started
       * with SIGINT ignored (a script's background job) would run programs
       * that Ctrl+C cannot stop. */
      for (int number = 1; number < NSIG; number++)
        if (number != SIGKILL && number != SIGSTOP)
          signal (number, SIG_DFL);
      sigemptyset (&no_signals);
      sigprocmask (SIG_SETMASK, &no_signals, NULL);
      execvp (child_argv[0], child_argv);
      _exit (127);
    }

  close (slave);
  if (ready[0] >= 0)
    {
      char byte;
      close (ready[1]);
      while (read (ready[0], &byte, 1) < 0 && errno == EINTR)
        ;
      close (ready[0]);
    }
  g_strfreev (child_argv);
  g_strfreev (child_envp);
  fcntl (master, F_SETFL, fcntl (master, F_GETFL) | O_NONBLOCK);
  fcntl (master, F_SETFD, FD_CLOEXEC);
  self->master = master;
  self->pid = (int) pid;
  self->read_source = g_unix_fd_add (master, G_IO_IN | G_IO_HUP | G_IO_ERR, on_master_readable, self);
  self->child_source = g_child_watch_add ((GPid) pid, on_child_exited, self);
  return TRUE;
}

/* A pseudo terminal for a program someone else starts: the caller gets the
 * terminal side and hands it to the program (a Flatpak host command, an
 * ssh -t that is not ours). */
static gboolean
posix_open_pty (GtkGhosttyPty *self, guint columns, guint rows, int *peer_fd, GError **error)
{
  int master, slave;
  char *slave_name;

  master = posix_openpt (O_RDWR | O_NOCTTY);
  if (master < 0 || grantpt (master) != 0 || unlockpt (master) != 0)
    {
      int saved = errno;
      if (master >= 0)
        close (master);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved), "Could not open a pseudo terminal: %s",
                   g_strerror (saved));
      return FALSE;
    }
  slave_name = g_strdup (ptsname (master));
  /* Opened before the size is set, as in posix_spawn_pty(). */
  slave = open (slave_name, O_RDWR | O_NOCTTY | O_CLOEXEC);
  g_free (slave_name);
  if (slave < 0)
    {
      int saved = errno;
      close (master);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved), "Could not open a pseudo terminal: %s",
                   g_strerror (saved));
      return FALSE;
    }
  posix_set_size (master, columns, rows, 0, 0);
  fcntl (master, F_SETFL, fcntl (master, F_GETFL) | O_NONBLOCK);
  fcntl (master, F_SETFD, FD_CLOEXEC);
  self->master = master;
  self->read_source = g_unix_fd_add (master, G_IO_IN | G_IO_HUP | G_IO_ERR, on_master_readable, self);
  *peer_fd = slave;
  return TRUE;
}

#else
/* ============================================================== Windows */

#ifndef PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE
# define PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE 0x00020016
#endif
#ifndef EXTENDED_STARTUPINFO_PRESENT
# define EXTENDED_STARTUPINFO_PRESENT 0x00080000
#endif

#define CLOSE_TIMEOUT_MS 2000
/* After the client exits, the console is closed once its output has been
 * quiet this long (or after the cap), so the final frame gets through. */
#define EXIT_QUIET_US (100 * 1000)
#define EXIT_QUIET_CAP_US (500 * 1000)

typedef void *GhosttyHPCON;
typedef HRESULT (WINAPI *CreatePseudoConsoleFn) (COORD, HANDLE, HANDLE, DWORD, GhosttyHPCON *);
typedef HRESULT (WINAPI *ResizePseudoConsoleFn) (GhosttyHPCON, COORD);
typedef void (WINAPI *ClosePseudoConsoleFn) (GhosttyHPCON);

typedef struct
{
  CreatePseudoConsoleFn create;
  ResizePseudoConsoleFn resize;
  ClosePseudoConsoleFn close;
} ConPtyApi;

struct _Io
{
  gatomicrefcount ref;
  GMutex lock;             /* console and process handles, console_closed */
  GCond closed_cond;       /* console_closed was set */
  GMutex input_lock;       /* input, input_closed */
  GCond input_cond;        /* there is input, or input_closed was set */
  InputQueue input;
  gboolean input_closed;   /* nothing more can be written */
  GMainContext *context;
  GWeakRef object;
  ConPtyApi api;
  GhosttyHPCON hpc;
  HANDLE input_write;      /* the writer thread's, once that runs */
  HANDLE output_read, process;
  volatile LONG64 last_output;  /* g_get_monotonic_time (); Interlocked access only */
  gboolean closing;        /* the thread that closes the console was started */
  gboolean console_closed; /* ClosePseudoConsole returned */
};

static gboolean
load_api_from (HMODULE module, const char *prefix, ConPtyApi *api)
{
  char name[64];
  g_snprintf (name, sizeof name, "%sCreatePseudoConsole", prefix);
  api->create = (CreatePseudoConsoleFn) (void *) GetProcAddress (module, name);
  g_snprintf (name, sizeof name, "%sResizePseudoConsole", prefix);
  api->resize = (ResizePseudoConsoleFn) (void *) GetProcAddress (module, name);
  g_snprintf (name, sizeof name, "%sClosePseudoConsole", prefix);
  api->close = (ClosePseudoConsoleFn) (void *) GetProcAddress (module, name);
  return api->create != NULL && api->resize != NULL && api->close != NULL;
}

static char *
module_directory (HMODULE module)
{
  wchar_t path[MAX_PATH];
  DWORD length = GetModuleFileNameW (module, path, MAX_PATH);
  char *utf8, *dir;
  if (length == 0 || length >= MAX_PATH)
    return NULL;
  utf8 = g_utf16_to_utf8 ((const gunichar2 *) path, length, NULL, NULL, NULL);
  dir = utf8 != NULL ? g_path_get_dirname (utf8) : NULL;
  g_free (utf8);
  return dir;
}

static gboolean
try_conpty_dll (const char *path, ConPtyApi *api)
{
  gunichar2 *wide;
  HMODULE module;
  if (!g_file_test (path, G_FILE_TEST_IS_REGULAR))
    return FALSE;
  wide = g_utf8_to_utf16 (path, -1, NULL, NULL, NULL);
  module = wide != NULL ? LoadLibraryW ((const wchar_t *) wide) : NULL;
  g_free (wide);
  if (module == NULL)
    return FALSE;
  if (!load_api_from (module, "Conpty", api))
    {
      FreeLibrary (module);
      return FALSE;
    }
  g_debug ("ConPTY: using %s", path);
  return TRUE;
}

/* GTK_GHOSTTY_CONPTY_DLL names a conpty.dll (or its folder), or "kernel32"
 * for the inbox console; otherwise a conpty.dll next to the program or next
 * to this library is used when there is one. */
static gboolean
load_conpty_api (ConPtyApi *api)
{
  static ConPtyApi cached;
  static gsize once = 0;
  if (g_once_init_enter (&once))
    {
      const char *override = g_getenv ("GTK_GHOSTTY_CONPTY_DLL");
      gboolean found = FALSE;
      memset (&cached, 0, sizeof cached);
      if (override != NULL && *override != '\0')
        {
          if (g_ascii_strcasecmp (override, "kernel32") != 0)
            {
              char *path = g_file_test (override, G_FILE_TEST_IS_DIR)
                             ? g_build_filename (override, "conpty.dll", NULL) : g_strdup (override);
              found = try_conpty_dll (path, &cached);
              g_free (path);
            }
        }
      else
        {
          HMODULE self_module = NULL;
          char *dirs[2];
          dirs[0] = module_directory (NULL);
          GetModuleHandleExW (GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                              (LPCWSTR) (void *) load_conpty_api, &self_module);
          dirs[1] = self_module != NULL ? module_directory (self_module) : NULL;
          for (int i = 0; i < 2 && !found; i++)
            if (dirs[i] != NULL)
              {
                char *path = g_build_filename (dirs[i], "conpty.dll", NULL);
                found = try_conpty_dll (path, &cached);
                g_free (path);
              }
          g_free (dirs[0]);
          g_free (dirs[1]);
        }
      if (!found && !load_api_from (GetModuleHandleW (L"kernel32.dll"), "", &cached))
        memset (&cached, 0, sizeof cached);
      g_once_init_leave (&once, 1);
    }
  *api = cached;
  return api->create != NULL;
}

static Io *
io_ref (Io *io)
{
  g_atomic_ref_count_inc (&io->ref);
  return io;
}

static void
io_close_handle (HANDLE *handle)
{
  if (*handle != NULL && *handle != INVALID_HANDLE_VALUE)
    CloseHandle (*handle);
  *handle = NULL;
}

static void
io_unref (Io *io)
{
  if (!g_atomic_ref_count_dec (&io->ref))
    return;
  io_close_handle (&io->input_write);
  io_close_handle (&io->output_read);
  io_close_handle (&io->process);
  g_weak_ref_clear (&io->object);
  g_main_context_unref (io->context);
  input_queue_clear (&io->input);
  g_mutex_clear (&io->lock);
  g_cond_clear (&io->closed_cond);
  g_mutex_clear (&io->input_lock);
  g_cond_clear (&io->input_cond);
  g_free (io);
}

static COORD
make_coord (guint columns, guint rows)
{
  COORD coord;
  coord.X = (SHORT) CLAMP (columns, 1, 0x7FFF);
  coord.Y = (SHORT) CLAMP (rows, 1, 0x7FFF);
  return coord;
}

typedef struct
{
  Io *io;
  enum { EVENT_OUTPUT, EVENT_EOF, EVENT_EXITED, EVENT_WRITABLE } type;
  GBytes *bytes;     /* output */
  int status;        /* exited */
} Event;

static void
event_free (gpointer data)
{
  Event *event = data;
  g_clear_pointer (&event->bytes, g_bytes_unref);
  io_unref (event->io);
  g_free (event);
}

static gboolean
dispatch_event (gpointer data)
{
  Event *event = data;
  GtkGhosttyPty *self = g_weak_ref_get (&event->io->object);
  if (self == NULL)
    return G_SOURCE_REMOVE;
  switch (event->type)
    {
    case EVENT_OUTPUT:
      g_signal_emit (self, signals[SIGNAL_OUTPUT], 0, event->bytes);
      break;
    case EVENT_EOF:
      self->eof = TRUE;
      break;
    case EVENT_EXITED:
      self->status = event->status;
      self->exit_seen = TRUE;
      break;
    case EVENT_WRITABLE:
      emit_writable (self);
      break;
    }
  maybe_emit_exited (self);
  g_object_unref (self);
  return G_SOURCE_REMOVE;
}

static void
post (Io *io, int type, GBytes *bytes, int status)
{
  Event *event = g_new0 (Event, 1);
  event->io = io_ref (io);
  event->type = type;
  event->bytes = bytes;
  event->status = status;
  g_main_context_invoke_full (io->context, G_PRIORITY_DEFAULT, dispatch_event, event, event_free);
}

static gpointer
reader_thread (gpointer data)
{
  Io *io = data;
  guint8 *buf = g_malloc (READ_SIZE);
  for (;;)
    {
      DWORD count = 0;
      if (!ReadFile (io->output_read, buf, READ_SIZE, &count, NULL) || count == 0)
        break;
      InterlockedExchange64 (&io->last_output, g_get_monotonic_time ());
      post (io, EVENT_OUTPUT, g_bytes_new (buf, count), 0);
    }
  g_free (buf);
  post (io, EVENT_EOF, NULL, 0);
  io_unref (io);
  return NULL;
}

/* Writes the queued input: WriteFile blocks while the console does not read,
 * which must not be the caller's problem. The only user of input_write. */
static gpointer
writer_thread (gpointer data)
{
  Io *io = data;
  g_mutex_lock (&io->input_lock);
  while (!io->input_closed)
    {
      gsize length = 0;
      const guint8 *bytes = input_queue_peek (&io->input, &length);
      DWORD written = 0;
      gboolean ok, room;
      if (bytes == NULL)
        {
          g_cond_wait (&io->input_cond, &io->input_lock);
          continue;
        }
      /* Only this thread takes from the queue, so the bytes stay put. */
      g_mutex_unlock (&io->input_lock);
      ok = WriteFile (io->input_write, bytes, (DWORD) length, &written, NULL);
      g_mutex_lock (&io->input_lock);
      if (!ok)
        break;  /* the console is gone */
      input_queue_consume (&io->input, written);
      room = input_queue_has_room_again (&io->input);
      if (room && !io->input_closed)
        post (io, EVENT_WRITABLE, NULL, 0);
    }
  io->input_closed = TRUE;
  input_queue_clear (&io->input);
  io_close_handle (&io->input_write);
  g_mutex_unlock (&io->input_lock);
  io_unref (io);
  return NULL;
}

static gpointer
close_console_thread (gpointer data)
{
  Io *io = data;
  GhosttyHPCON hpc;
  /* Cleared before the call, so that nothing resizes a closing console. */
  g_mutex_lock (&io->lock);
  hpc = io->hpc;
  io->hpc = NULL;
  g_mutex_unlock (&io->lock);
  if (hpc != NULL)
    io->api.close (hpc);
  g_mutex_lock (&io->lock);
  io->console_closed = TRUE;
  g_cond_broadcast (&io->closed_cond);
  g_mutex_unlock (&io->lock);
  io_unref (io);
  return NULL;
}

/* Starts ClosePseudoConsole on its own thread (once) and waits up to
 * timeout_ms for it to return; TRUE when the console is closed. */
static gboolean
close_console (Io *io, guint timeout_ms)
{
  gint64 deadline = g_get_monotonic_time () + (gint64) timeout_ms * 1000;
  gboolean closed;
  g_mutex_lock (&io->lock);
  if (!io->closing)
    {
      io->closing = TRUE;
      g_thread_unref (g_thread_new ("gtkghostty-conpty-close", close_console_thread, io_ref (io)));
    }
  while (!io->console_closed)
    if (!g_cond_wait_until (&io->closed_cond, &io->lock, deadline))
      break;
  closed = io->console_closed;
  g_mutex_unlock (&io->lock);
  return closed;
}

static void
terminate_if_alive (Io *io)
{
  /* A client closed before it finished attaching survives ClosePseudoConsole
   * together with its console host (measured with cmd.exe and ssh.exe
   * through conpty.dll 1.25); end it as Neovim's ConPTY host does. */
  g_mutex_lock (&io->lock);
  if (io->process != NULL && WaitForSingleObject (io->process, 0) != WAIT_OBJECT_0)
    TerminateProcess (io->process, 1);
  g_mutex_unlock (&io->lock);
}

static gpointer
exit_thread (gpointer data)
{
  Io *io = data;
  DWORD code = 0;
  gint64 deadline;
  WaitForSingleObject (io->process, INFINITE);
  /* The client is gone; conhost may still be rendering its last frame. */
  deadline = g_get_monotonic_time () + EXIT_QUIET_CAP_US;
  while (g_get_monotonic_time () < deadline
         && g_get_monotonic_time () - InterlockedCompareExchange64 (&io->last_output, 0, 0) < EXIT_QUIET_US)
    g_usleep (20 * 1000);
  if (!close_console (io, CLOSE_TIMEOUT_MS))
    g_warning ("ClosePseudoConsole did not return within %d ms", CLOSE_TIMEOUT_MS);
  /* No more input. A write the writer is blocked in failed when the console
   * closed its end of the pipe. */
  g_mutex_lock (&io->input_lock);
  io->input_closed = TRUE;
  g_cond_signal (&io->input_cond);
  g_mutex_unlock (&io->input_lock);
  g_mutex_lock (&io->lock);
  GetExitCodeProcess (io->process, &code);
  g_mutex_unlock (&io->lock);
  post (io, EVENT_EXITED, NULL, (int) code);
  io_unref (io);
  return NULL;
}

/* Quote arguments the way the Microsoft C runtime parses them back: an
 * empty argument or one with a space or tab is wrapped in quotes; a quote is
 * escaped and the backslashes before it doubled. */
static char *
windows_command_line (const char * const *argv)
{
  GString *line = g_string_new (NULL);
  for (int i = 0; argv[i] != NULL; i++)
    {
      const char *arg = argv[i];
      gboolean quote = arg[0] == '\0' || strchr (arg, ' ') != NULL || strchr (arg, '\t') != NULL;
      int backslashes = 0;
      if (i > 0)
        g_string_append_c (line, ' ');
      if (quote)
        g_string_append_c (line, '"');
      for (const char *p = arg; *p != '\0'; p++)
        {
          if (*p == '\\')
            backslashes++;
          else if (*p == '"')
            {
              for (int k = 0; k < backslashes * 2; k++)
                g_string_append_c (line, '\\');
              g_string_append (line, "\\\"");
              backslashes = 0;
            }
          else
            {
              for (int k = 0; k < backslashes; k++)
                g_string_append_c (line, '\\');
              g_string_append_c (line, *p);
              backslashes = 0;
            }
        }
      for (int k = 0; k < (quote ? backslashes * 2 : backslashes); k++)
        g_string_append_c (line, '\\');
      if (quote)
        g_string_append_c (line, '"');
    }
  return g_string_free (line, FALSE);
}

/* "NAME=value\0...\0\0" in UTF-16. Each entry is converted on its own:
 * g_utf8_to_utf16 stops at the first NUL even when given a length. */
static gunichar2 *
environment_block (const char * const *envp)
{
  GArray *block = g_array_new (FALSE, FALSE, sizeof (gunichar2));
  const gunichar2 nul = 0;
  for (int i = 0; envp[i] != NULL; i++)
    {
      glong length = 0;
      gunichar2 *entry = g_utf8_to_utf16 (envp[i], -1, NULL, &length, NULL);
      if (entry == NULL)
        continue;  /* not UTF-8: leave the variable out */
      g_array_append_vals (block, entry, (guint) length);
      g_array_append_val (block, nul);
      g_free (entry);
    }
  g_array_append_val (block, nul);
  if (block->len == 1)
    g_array_append_val (block, nul);  /* an empty block is two NULs */
  return (gunichar2 *) g_array_free (block, FALSE);
}

static gboolean
win_spawn_pty (GtkGhosttyPty *self, const char * const *argv, const char * const *envp,
               const char *cwd, guint columns, guint rows, GError **error)
{
  Io *io;
  HANDLE input_read = NULL, output_write = NULL;
  SIZE_T attribute_size = 0;
  LPPROC_THREAD_ATTRIBUTE_LIST attributes = NULL;
  STARTUPINFOEXW startup;
  PROCESS_INFORMATION process;
  char *command;
  gunichar2 *wide_command = NULL, *wide_cwd = NULL, *wide_env = NULL;
  HRESULT hr;
  BOOL ok;

  io = g_new0 (Io, 1);
  g_atomic_ref_count_init (&io->ref);
  g_mutex_init (&io->lock);
  g_cond_init (&io->closed_cond);
  g_mutex_init (&io->input_lock);
  g_cond_init (&io->input_cond);
  io->context = g_main_context_ref_thread_default ();
  g_weak_ref_init (&io->object, self);
  io->last_output = g_get_monotonic_time ();

  if (!load_conpty_api (&io->api))
    {
      g_set_error (error, G_IO_ERROR, G_IO_ERROR_NOT_SUPPORTED, "ConPTY is not available (Windows 10 1809 or later)");
      io_unref (io);
      return FALSE;
    }
  if (!CreatePipe (&input_read, &io->input_write, NULL, 0)
      || !CreatePipe (&io->output_read, &output_write, NULL, 0))
    {
      g_set_error (error, G_IO_ERROR, G_IO_ERROR_FAILED, "CreatePipe failed (%lu)", GetLastError ());
      io_close_handle (&input_read);
      io_close_handle (&output_write);
      io_unref (io);
      return FALSE;
    }
  hr = io->api.create (make_coord (columns, rows), input_read, output_write, 0, &io->hpc);
  if (FAILED (hr))
    {
      g_set_error (error, G_IO_ERROR, G_IO_ERROR_FAILED, "CreatePseudoConsole failed: HRESULT 0x%08lX",
                   (unsigned long) hr);
      io_close_handle (&input_read);
      io_close_handle (&output_write);
      io_unref (io);
      return FALSE;
    }

  InitializeProcThreadAttributeList (NULL, 1, 0, &attribute_size);
  attributes = g_malloc0 (attribute_size);
  InitializeProcThreadAttributeList (attributes, 1, 0, &attribute_size);
  /* The attribute value is the HPCON itself, passed by value as lpValue. */
  UpdateProcThreadAttribute (attributes, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, io->hpc,
                             sizeof (GhosttyHPCON), NULL, NULL);
  memset (&startup, 0, sizeof startup);
  startup.StartupInfo.cb = sizeof startup;
  /* Without STARTF_USESTDHANDLES a child of a process whose own stdio is
   * redirected inherits those handles instead of the pseudo console's. */
  startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
  startup.lpAttributeList = attributes;
  memset (&process, 0, sizeof process);

  command = windows_command_line (argv);
  wide_command = g_utf8_to_utf16 (command, -1, NULL, NULL, NULL);
  wide_cwd = cwd != NULL ? g_utf8_to_utf16 (cwd, -1, NULL, NULL, NULL) : NULL;
  wide_env = envp != NULL ? environment_block (envp) : NULL;
  ok = wide_command != NULL
       && CreateProcessW (NULL, (wchar_t *) wide_command, NULL, NULL, FALSE,
                          EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT, wide_env,
                          (const wchar_t *) wide_cwd, &startup.StartupInfo, &process);
  DeleteProcThreadAttributeList (attributes);
  g_free (attributes);
  g_free (command);
  g_free (wide_command);
  g_free (wide_cwd);
  g_free (wide_env);
  /* The console holds its own references to these ends now. */
  io_close_handle (&input_read);
  io_close_handle (&output_write);
  if (!ok)
    {
      DWORD code = GetLastError ();
      g_set_error (error, G_IO_ERROR, G_IO_ERROR_FAILED, "Could not start %s (error %lu)", argv[0], code);
      /* Nothing reads the output yet; the console's first frame fits in the
       * pipe buffer, so closing it here does not block. */
      io->api.close (io->hpc);
      io->hpc = NULL;
      io_unref (io);
      return FALSE;
    }

  CloseHandle (process.hThread);
  io->process = process.hProcess;
  self->pid = (int) process.dwProcessId;
  self->io = io;
  g_thread_unref (g_thread_new ("gtkghostty-conpty-read", reader_thread, io_ref (io)));
  g_thread_unref (g_thread_new ("gtkghostty-conpty-write", writer_thread, io_ref (io)));
  g_thread_unref (g_thread_new ("gtkghostty-conpty-exit", exit_thread, io_ref (io)));
  return TRUE;
}

#endif /* G_OS_WIN32 */

/* ============================================================ public API */

/**
 * gtk_ghostty_pty_spawn:
 * @argv: (array zero-terminated=1): the program and its arguments; on POSIX
 *   argv[0] is looked up on PATH, on Windows as CreateProcess does
 * @envp: (array zero-terminated=1) (nullable): the environment, or `NULL` to
 *   inherit this process's
 * @cwd: (type filename) (nullable): working directory, or `NULL`
 * @columns: initial columns
 * @rows: initial rows
 * @error: return location for an error
 *
 * Starts `argv` on a new pseudo terminal. Connect [signal@GtkGhostty.Pty::output] and
 * [signal@GtkGhostty.Pty::exited], or call [method@GtkGhostty.Pty.attach].
 *
 * Returns: (transfer full): the running program, or `NULL` with `error` set
 */
GtkGhosttyPty *
gtk_ghostty_pty_spawn (const char * const *argv, const char * const *envp, const char *cwd,
                       guint columns, guint rows, GError **error)
{
  GtkGhosttyPty *self;
  gboolean ok;

  g_return_val_if_fail (argv != NULL && argv[0] != NULL, NULL);
  g_return_val_if_fail (error == NULL || *error == NULL, NULL);

  self = g_object_new (GTK_GHOSTTY_TYPE_PTY, NULL);
#ifdef G_OS_WIN32
  ok = win_spawn_pty (self, argv, envp, cwd, MAX (1, columns), MAX (1, rows), error);
#else
  ok = posix_spawn_pty (self, argv, envp, cwd, MAX (1, columns), MAX (1, rows), error);
#endif
  if (!ok)
    {
      self->exit_seen = TRUE;  /* nothing was started: dispose has nothing to end */
      self->exited_emitted = TRUE;
      g_object_unref (self);
      return NULL;
    }
  return self;
}

/**
 * gtk_ghostty_pty_open:
 * @columns: initial width in cells
 * @rows: initial height in cells
 * @peer_fd: (out): the terminal side of the pseudo terminal, for the caller
 * @error: return location for an error
 *
 * A pseudo terminal for a program the caller starts some other way: for
 * example on the host, from a Flatpak sandbox (Flatpak's HostCommand, with
 * `peer_fd` as the program's standard input, output and error).
 *
 * The caller owns `peer_fd` and closes it once the program has it. It tells
 * the pty the program's process id with [method@GtkGhostty.Pty.set_pid] (or not,
 * when it is not ours to signal) and, when the program has exited,
 * [method@GtkGhostty.Pty.child_exited]: [signal@GtkGhostty.Pty::exited] follows, after the
 * last output. [method@GtkGhostty.Pty.terminate] only signals a pid that was set;
 * dropping the last reference closes the pseudo terminal, which hangs up
 * on the program.
 *
 * Not available on Windows.
 *
 * Returns: (transfer full): the pty, or `NULL` with `error` set
 *
 * Since: 0.7.0
 */
GtkGhosttyPty *
gtk_ghostty_pty_open (guint columns, guint rows, int *peer_fd, GError **error)
{
  g_return_val_if_fail (peer_fd != NULL, NULL);
  g_return_val_if_fail (error == NULL || *error == NULL, NULL);

  *peer_fd = -1;
#ifdef G_OS_WIN32
  g_set_error_literal (error, G_IO_ERROR, G_IO_ERROR_NOT_SUPPORTED,
                       "A pseudo console cannot be opened without its program");
  return NULL;
#else
  GtkGhosttyPty *self = g_object_new (GTK_GHOSTTY_TYPE_PTY, NULL);
  if (!posix_open_pty (self, MAX (1, columns), MAX (1, rows), peer_fd, error))
    {
      self->exit_seen = TRUE;
      self->exited_emitted = TRUE;
      g_object_unref (self);
      return NULL;
    }
  return self;
#endif
}

/**
 * gtk_ghostty_pty_set_pid:
 * @self: a pty from [func@GtkGhostty.Pty.open]
 * @pid: the process id of the program on its terminal side
 *
 * For [method@GtkGhostty.Pty.get_pid] and [method@GtkGhostty.Pty.terminate]. Only for
 * a process in this process's pid namespace (a Flatpak host command's is
 * not: signal that one through Flatpak instead).
 *
 * Since: 0.7.0
 */
void
gtk_ghostty_pty_set_pid (GtkGhosttyPty *self, int pid)
{
  g_return_if_fail (GTK_GHOSTTY_IS_PTY (self));
  self->pid = pid;
}

/**
 * gtk_ghostty_pty_child_exited:
 * @self: a pty from [func@GtkGhostty.Pty.open]
 * @status: the program's exit code (128 + signal number when killed)
 *
 * The program the caller started on the terminal side has exited.
 * [signal@GtkGhostty.Pty::exited] is emitted after the output still buffered.
 *
 * Since: 0.7.0
 */
void
gtk_ghostty_pty_child_exited (GtkGhosttyPty *self, int status)
{
  g_return_if_fail (GTK_GHOSTTY_IS_PTY (self));
#ifndef G_OS_WIN32
  if (self->exit_seen)
    return;
  self->status = status;
  posix_finish (self);
#endif
}

/**
 * gtk_ghostty_pty_write_data:
 * @self: the pty
 * @data: (array length=length): bytes for the program
 * @length: number of bytes
 *
 * Never blocks: what the program does not take yet is queued, in order.
 * While 16 MiB or more is waiting nothing is added: the write is refused as
 * a whole, and [signal@GtkGhostty.Pty::writable] says when to try again. A write that
 * starts below that is taken whole, whatever its size.
 *
 * Returns: `FALSE` when nothing was taken: too much input is waiting, or the
 *   program is gone
 */
gboolean
gtk_ghostty_pty_write_data (GtkGhosttyPty *self, const guint8 *data, gsize length)
{
  gboolean taken = FALSE;
  g_return_val_if_fail (GTK_GHOSTTY_IS_PTY (self), FALSE);
  if (self->exited_emitted)
    return FALSE;
  if (length == 0)
    return TRUE;
#ifdef G_OS_WIN32
  if (self->io != NULL)
  {
    Io *io = self->io;
    g_mutex_lock (&io->input_lock);
    taken = !io->input_closed && input_queue_push (&io->input, data, length);
    if (taken)
      g_cond_signal (&io->input_cond);
    g_mutex_unlock (&io->input_lock);
  }
#else
  taken = self->master >= 0 && input_queue_push (&self->input, data, length);
  if (taken && self->write_source == 0)
    posix_flush (self);
#endif
  return taken;
}

/**
 * gtk_ghostty_pty_write:
 * @self: the pty
 * @data: bytes for the program
 *
 * As [method@GtkGhostty.Pty.write_data].
 *
 * Returns: `FALSE` when nothing was taken: too much input is waiting, or the
 *   program is gone
 */
gboolean
gtk_ghostty_pty_write (GtkGhosttyPty *self, GBytes *data)
{
  gsize length = 0;
  const guint8 *bytes;
  g_return_val_if_fail (data != NULL, FALSE);
  bytes = g_bytes_get_data (data, &length);
  return gtk_ghostty_pty_write_data (self, bytes, length);
}

/**
 * gtk_ghostty_pty_resize:
 * @self: the pty
 * @columns: columns
 * @rows: rows
 *
 * Tells the program the terminal's new size (SIGWINCH on POSIX, a
 * ConPTY resize on Windows). [method@GtkGhostty.Pty.attach] does this for you.
 */
void
gtk_ghostty_pty_resize (GtkGhosttyPty *self, guint columns, guint rows)
{
  g_return_if_fail (GTK_GHOSTTY_IS_PTY (self));
#ifdef G_OS_WIN32
  if (self->io == NULL)
    return;
  g_mutex_lock (&self->io->lock);
  if (self->io->hpc != NULL)
    self->io->api.resize (self->io->hpc, make_coord (columns, rows));
  g_mutex_unlock (&self->io->lock);
#else
  if (self->master >= 0)
    posix_set_size (self->master, columns, rows, self->cell_width, self->cell_height);
#endif
}

/**
 * gtk_ghostty_pty_terminate:
 * @self: the pty
 *
 * Ends the program (SIGHUP to its process group on POSIX, as when a
 * terminal window closes; TerminateProcess and closing the console on
 * Windows). [signal@GtkGhostty.Pty::exited] follows.
 */
void
gtk_ghostty_pty_terminate (GtkGhosttyPty *self)
{
  g_return_if_fail (GTK_GHOSTTY_IS_PTY (self));
  if (self->exit_seen)
    return;
#ifdef G_OS_WIN32
  if (self->io != NULL)
    terminate_if_alive (self->io);
#else
  if (self->pid > 0)
    kill (-(pid_t) self->pid, SIGHUP);
#endif
}

/**
 * gtk_ghostty_pty_get_pid:
 * @self: the pty
 *
 * The process id of the program.
 *
 * Returns: the program's process id
 */
int
gtk_ghostty_pty_get_pid (GtkGhosttyPty *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_PTY (self), 0);
  return self->pid;
}

/**
 * gtk_ghostty_pty_get_foreground_pid:
 * @self: the pty
 *
 * The process group in the foreground of the pseudo terminal: the program's
 * own ([method@GtkGhostty.Pty.get_pid], since it leads its session) while it waits
 * at a prompt, another while a shell runs a job. Applications compare the
 * two to ask before closing a terminal that is busy.
 *
 * Windows pseudo consoles have no foreground process: there, and once the
 * program has exited, the result is -1.
 *
 * Returns: the foreground process group id, or -1 when unknown
 *
 * Since: 0.6.0
 */
int
gtk_ghostty_pty_get_foreground_pid (GtkGhosttyPty *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_PTY (self), -1);
#ifdef G_OS_WIN32
  return -1;
#else
  if (self->exit_seen || self->master < 0)
    return -1;
  pid_t group = tcgetpgrp (self->master);
  return group > 0 ? (int) group : -1;
#endif
}

/**
 * gtk_ghostty_pty_is_running:
 * @self: the pty
 *
 * Whether the program is still running, or has output left to show.
 *
 * Returns: `FALSE` once [signal@GtkGhostty.Pty::exited] was emitted
 */
gboolean
gtk_ghostty_pty_is_running (GtkGhosttyPty *self)
{
  g_return_val_if_fail (GTK_GHOSTTY_IS_PTY (self), FALSE);
  return !self->exited_emitted;
}

static void
on_terminal_bytes (GtkGhosttyTerminal *terminal, GBytes *data, GtkGhosttyPty *self)
{
  if (gtk_ghostty_pty_write (self, data) || self->exit_seen || self->input_lost)
    return;
  self->input_lost = TRUE;  /* once, until there is room again */
  g_warning ("The program does not read its input; more input from its terminal is ignored");
}

static void
on_terminal_size (GtkGhosttyTerminal *terminal, guint columns, guint rows, guint cell_width,
                  guint cell_height, GtkGhosttyPty *self)
{
  self->cell_width = cell_width;
  self->cell_height = cell_height;
  gtk_ghostty_pty_resize (self, columns, rows);
}

static void
on_pty_output (GtkGhosttyPty *self, GBytes *data, GtkGhosttyTerminal *terminal)
{
  gtk_ghostty_terminal_feed (terminal, data);
}

/**
 * gtk_ghostty_pty_attach:
 * @self: the pty
 * @terminal: the terminal to show it in
 *
 * Feeds the program's output to `terminal` and writes the terminal's input
 * and replies back; resizes follow the terminal. Input typed or pasted while
 * the program leaves 16 MiB unread is ignored (see
 * [method@GtkGhostty.Pty.write_data]). On Windows the terminal is
 * also set to the legacy keyboard and to keep its history on resize, as
 * ConPTY needs.
 *
 * A pty has one terminal at a time: attaching the one it already has does
 * nothing, and attaching another detaches the first (see
 * [method@GtkGhostty.Pty.detach]). The connections also end when either object is
 * disposed of.
 */
void
gtk_ghostty_pty_attach (GtkGhosttyPty *self, GtkGhosttyTerminal *terminal)
{
  g_return_if_fail (GTK_GHOSTTY_IS_PTY (self));
  g_return_if_fail (GTK_GHOSTTY_IS_TERMINAL (terminal));
  if (self->terminal == terminal)
    return;
  gtk_ghostty_pty_detach (self);
  g_set_weak_pointer (&self->terminal, terminal);
#ifdef G_OS_WIN32
  gtk_ghostty_terminal_set_legacy_keyboard (terminal, TRUE);
  gtk_ghostty_terminal_set_pull_history_on_grow (terminal, FALSE);
#endif
  g_signal_connect_object (terminal, "input", G_CALLBACK (on_terminal_bytes), self, 0);
  g_signal_connect_object (terminal, "reply", G_CALLBACK (on_terminal_bytes), self, 0);
  g_signal_connect_object (terminal, "size-changed", G_CALLBACK (on_terminal_size), self, 0);
  g_signal_connect_object (self, "output", G_CALLBACK (on_pty_output), terminal, 0);
  /* The size in pixels from the start: the grid may not change again. */
  gtk_ghostty_terminal_get_cell_size (terminal, &self->cell_width, &self->cell_height);
  gtk_ghostty_pty_resize (self, gtk_ghostty_terminal_get_columns (terminal),
                          gtk_ghostty_terminal_get_rows (terminal));
}

/**
 * gtk_ghostty_pty_detach:
 * @self: the pty
 *
 * Undoes [method@GtkGhostty.Pty.attach]: the terminal keeps what it shows and its
 * settings, but gets no more output, and its input no longer reaches the
 * program. The program runs on, and [signal@GtkGhostty.Pty::output] is still emitted:
 * output that arrives while no terminal is attached is not kept for the next
 * one. Does nothing when no terminal is attached.
 *
 * Since: 0.10.0
 */
void
gtk_ghostty_pty_detach (GtkGhosttyPty *self)
{
  GtkGhosttyTerminal *terminal;
  g_return_if_fail (GTK_GHOSTTY_IS_PTY (self));
  terminal = self->terminal;
  if (terminal == NULL)
    return;
  g_signal_handlers_disconnect_by_func (terminal, on_terminal_bytes, self);  /* input and reply */
  g_signal_handlers_disconnect_by_func (terminal, on_terminal_size, self);
  g_signal_handlers_disconnect_by_func (self, on_pty_output, terminal);
  g_clear_weak_pointer (&self->terminal);
}

/* ------------------------------------------------------------- GObject */

static void
gtk_ghostty_pty_dispose (GObject *object)
{
  GtkGhosttyPty *self = GTK_GHOSTTY_PTY (object);
  gtk_ghostty_pty_detach (self);
  /* Dropping the last reference to a running program ends it. */
  if (!self->exit_seen)
    gtk_ghostty_pty_terminate (self);
#ifdef G_OS_WIN32
  if (self->io != NULL)
    {
      g_weak_ref_set (&self->io->object, NULL);
      io_unref (self->io);
      self->io = NULL;
    }
#else
  if (self->child_source != 0)
    {
      g_clear_handle_id (&self->child_source, g_source_remove);
      g_child_watch_add ((GPid) self->pid, reap_only, NULL);
    }
  posix_close_master (self);
#endif
  G_OBJECT_CLASS (gtk_ghostty_pty_parent_class)->dispose (object);
}

static void
gtk_ghostty_pty_finalize (GObject *object)
{
#ifndef G_OS_WIN32
  GtkGhosttyPty *self = GTK_GHOSTTY_PTY (object);
  input_queue_clear (&self->input);
#endif
  G_OBJECT_CLASS (gtk_ghostty_pty_parent_class)->finalize (object);
}

static void
gtk_ghostty_pty_class_init (GtkGhosttyPtyClass *klass)
{
  GObjectClass *object_class = G_OBJECT_CLASS (klass);
  object_class->dispose = gtk_ghostty_pty_dispose;
  object_class->finalize = gtk_ghostty_pty_finalize;

  /**
   * GtkGhosttyPty::output:
   * @self: the pty
   * @data: what the program wrote
   *
   * Output from the program, for [method@GtkGhostty.Terminal.feed].
   * [method@GtkGhostty.Pty.attach] connects it for you.
   */
  signals[SIGNAL_OUTPUT] = g_signal_new ("output", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST,
                                         0, NULL, NULL, NULL, G_TYPE_NONE, 1, G_TYPE_BYTES);
  /**
   * GtkGhosttyPty::exited:
   * @self: the pty
   * @status: exit code (128 + signal number when killed by a signal on POSIX)
   *
   * Emitted once, after the last [signal@GtkGhostty.Pty::output].
   */
  signals[SIGNAL_EXITED] = g_signal_new ("exited", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST,
                                         0, NULL, NULL, NULL, G_TYPE_NONE, 1, G_TYPE_INT);
  /**
   * GtkGhosttyPty::writable:
   * @self: the pty
   *
   * After [method@GtkGhostty.Pty.write_data] refused a write because too much
   * input was waiting: the program has read enough of it to take more.
   *
   * Since: 0.10.0
   */
  signals[SIGNAL_WRITABLE] = g_signal_new ("writable", G_TYPE_FROM_CLASS (klass), G_SIGNAL_RUN_LAST,
                                           0, NULL, NULL, NULL, G_TYPE_NONE, 0);
}

static void
gtk_ghostty_pty_init (GtkGhosttyPty *self)
{
#ifndef G_OS_WIN32
  self->master = -1;
#endif
}
