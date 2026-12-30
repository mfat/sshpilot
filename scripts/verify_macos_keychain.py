#!/usr/bin/env python3
"""What the macOS Keychain lets another build of an ad-hoc signed app do.

The app has no Developer ID, so each build is a different program to the
Keychain. Two builds of one small program stand in for the old and the new
app. Dialogs are switched off: -25308 means "would have asked the user".
Uses a scratch keychain and puts the previous default and search list back.
"""

import re
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = r"""
#include <Security/Security.h>
#include <stdio.h>
#include <string.h>
const char *build = BUILD;
int main(int argc, char **argv) {
  SecKeychainSetUserInteractionAllowed(false);
  CFStringRef account = CFStringCreateWithCString(NULL, argv[2], kCFStringEncodingUTF8);
  CFMutableDictionaryRef q = CFDictionaryCreateMutable(NULL, 0,
      &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
  CFDictionarySetValue(q, kSecClass, kSecClassGenericPassword);
  CFDictionarySetValue(q, kSecAttrService, CFSTR("sshPilotKeychainCheck"));
  CFDictionarySetValue(q, kSecAttrAccount, account);
  OSStatus s = -1;
  if (!strcmp(argv[1], "add")) {
    CFDictionarySetValue(q, kSecValueData, CFDataCreate(NULL, (const UInt8 *)"pw", 2));
    s = SecItemAdd(q, NULL);
  } else if (!strcmp(argv[1], "get")) {
    CFTypeRef data = NULL;
    CFDictionarySetValue(q, kSecReturnData, kCFBooleanTrue);
    s = SecItemCopyMatching(q, &data);
  } else if (!strcmp(argv[1], "delete")) {
    s = SecItemDelete(q);
  }
  printf("%d\n", (int)s);
  return 0;
}
"""


def run(*argv, check=True):
    done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    if check and done.returncode:
        sys.exit(f"{argv[0]} failed: {done.stderr}")
    return done


def paths(text):
    return re.findall(r'"([^"]+)"', text)


def main():
    if sys.platform != "darwin":
        sys.exit("macOS only")
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "k.c").write_text(SOURCE)
        for build in ("old", "new"):
            run("clang", "-w", f'-DBUILD="{build}"', "-framework", "Security",
                "-framework", "CoreFoundation", "-o", str(work / build), str(work / "k.c"))
            run("codesign", "--sign", "-", "--force", "--identifier",
                "io.github.mfat.sshpilot", str(work / build))

        def step(build, action, account):
            status = run(str(work / build), action, account).stdout.strip()
            print(f"{build:9}{action:7}{account:10}{status}", flush=True)

        def tool_delete(account):
            done = run("/usr/bin/security", "delete-generic-password", "-s",
                       "sshPilotKeychainCheck", "-a", account, check=False)
            print(f"{'security':9}{'delete':7}{account:10}exit {done.returncode} "
                  f"{done.stderr.strip()}", flush=True)

        default = paths(run("security", "default-keychain", check=False).stdout)
        search = paths(run("security", "list-keychains", "-d", "user").stdout)
        keychain = str(work / "check.keychain-db")
        run("security", "create-keychain", "-p", "x", keychain)
        try:
            run("security", "unlock-keychain", "-p", "x", keychain)
            run("security", "list-keychains", "-d", "user", "-s", keychain)
            run("security", "default-keychain", "-s", keychain)
            # Same build: no question expected.
            step("old", "add", "a")
            step("old", "get", "a")
            # After an update: read, delete, and delete with Apple's tool.
            step("new", "get", "a")
            step("new", "delete", "a")
            step("old", "get", "a")
            step("old", "add", "b")
            tool_delete("b")
            step("old", "get", "b")
            # An entry the new build saves again.
            step("new", "add", "c")
            step("new", "get", "c")
            step("new", "delete", "c")
        finally:
            run("security", "list-keychains", "-d", "user", "-s", *search, check=False)
            if default:
                run("security", "default-keychain", "-s", default[0], check=False)
            run("security", "delete-keychain", keychain, check=False)


if __name__ == "__main__":
    main()
