/* Modified 2026-10-21: experimental AD103 32GB GA102-pair port; see PORT-NOTES.txt. */
#pragma once
#include "port.h"
EFI_STATUS GuIoOpen(EFI_HANDLE Image,EFI_SYSTEM_TABLE *Table);
EFI_STATUS GuIoClose(VOID);
VOID GuCloseLogForHalt(VOID);
VOID GuCheckpointReport(VOID);
BOOLEAN GuLocalEsp(EFI_HANDLE Handle);
BOOLEAN GuIsBootVolume(EFI_HANDLE Handle);
BOOLEAN GuIsPayloadVolume(EFI_HANDLE Handle);
EFI_STATUS GuLoadAssets(VOID);
EFI_STATUS GuSavePromDump(const VOID *Data,UINTN Size);
VOID GuReleaseAssets(VOID);
BOOLEAN GuLogReady(VOID);
extern BOOLEAN GuScreenDetached;
VOID GuConsole(const char *Text);
BOOLEAN GuAttemptFlagPresent(VOID);
EFI_STATUS GuAttemptFlagSet(VOID);
VOID GuAttemptFlagClear(VOID);
