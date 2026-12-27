#include <windows.h>
#include <stdio.h>
#include <wchar.h>
int wmain(void){
  wchar_t *cl=GetCommandLineW(); int q=0;
  while(*cl && (q || (*cl!=L' ' && *cl!=L'\t'))){ if(*cl==L'"') q=!q; cl++; }
  wchar_t exe[MAX_PATH]; GetModuleFileNameW(NULL,exe,MAX_PATH);
  wchar_t *s=wcsrchr(exe,L'\\'); *s=0;
  static wchar_t cmd[32768];
  swprintf(cmd,32768,L"\"%ls\\python.exe\" -m ziglang cc -target x86_64-windows-gnu -isystem C:/Users/mohar/Documents/Arduino/k210-build/venv/Lib/site-packages/ziglang/lib/include -isystem C:/Users/mohar/Documents/Arduino/k210-build/venv/Lib/site-packages/ziglang/lib/libc/include/any-windows-any%ls -Wno-error -DMICROPY_GCREGS_SETJMP=1 -DMICROPY_NLR_SETJMP=1",exe,cl);
  STARTUPINFOW si={sizeof si}; PROCESS_INFORMATION pi;
  if(!CreateProcessW(NULL,cmd,NULL,NULL,TRUE,0,NULL,NULL,&si,&pi)) return 127;
  WaitForSingleObject(pi.hProcess,INFINITE); DWORD rc; GetExitCodeProcess(pi.hProcess,&rc); return rc;
}
