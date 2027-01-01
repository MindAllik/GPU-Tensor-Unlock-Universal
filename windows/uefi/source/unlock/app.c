/* Modified 2026-10-21: experimental AD103 32GB GA102-pair port; see PORT-NOTES.txt. */
#include "app.h"
#include "app_io.h"
#include "compat/compat.h"
#include "checks.h"
#include "sha256.h"
#include "prom_profile.h"
#include "ownership.h"
#include "local_profile.h"
#include "vendor/unlock_610.h"
#include "vendor/gfw_eval.h"
#include "vendor/vbios_610.h"
#include "vendor/prep_610.h"
#include <Protocol/GraphicsOutput.h>
#include <IndustryStandard/Acpi.h>
#include <Guid/GlobalVariable.h>
static EFI_GUID PciGuid=EFI_PCI_IO_PROTOCOL_GUID,GopGuid=EFI_GRAPHICS_OUTPUT_PROTOCOL_GUID,
  PathGuid=EFI_DEVICE_PATH_PROTOCOL_GUID,GlobalGuid=EFI_GLOBAL_VARIABLE;
static EFI_SYSTEM_TABLE *Table;
static UINT32 InitialConfig[64];
static BOOLEAN InitialBootBme;
static UINT16 InitialBootCommand;
static UINT64 InitialPciAttributes;
static const char *Stage;
static BOOLEAN ExpectDetached;
static BOOLEAN DriverReleased;
static GU_RELEASE_OWNER PendingOwner;
typedef struct { EFI_HANDLE handle,parent; VOID *gop; UINT64 base,size; UINT32 width,height,stride,format; } OTHER_DISPLAY;
static OTHER_DISPLAY OtherDisplays[8];
static UINTN OtherCount;
static BOOLEAN DisplaysLatched;
static UINTN InitialTargetMatched;
static UINT32 LatchedChip;
static EFI_STATUS Step(EFI_STATUS Status) {
  GuLog("CHECK stage=%s status=%#llx\n",Stage,(unsigned long long)Status);
  return !GuLogReady() && !EFI_ERROR(Status)?EFI_DEVICE_ERROR:Status;
}
static VOID ConfigLog(const UINT32 *Config) {
  for(UINTN i=0;i<64;i+=4)GuLog("config[%02x]=%08x %08x %08x %08x\n",
    (unsigned)(i*4),Config[i],Config[i+1],Config[i+2],Config[i+3]);
}
static VOID PathLog(const char *Tag,const EFI_DEVICE_PATH_PROTOCOL *Path) {
  static const char digits[]="0123456789abcdef";char hex[201];UINTN i=0;
  if(!Path){GuLog("%s path=(null)\n",Tag);return;}
  while(i<190 && !(Path->Type==0x7f && Path->SubType==0xff)) {
    const UINT8 *p=(const UINT8*)Path;UINTN len=(UINTN)Path->Length[0]|((UINTN)Path->Length[1]<<8);
    for(UINTN k=0;k<len && i<190;k++){hex[i++]=digits[p[k]>>4];hex[i++]=digits[p[k]&15];}
    if(!len)break;Path=(const EFI_DEVICE_PATH_PROTOCOL*)((const UINT8*)Path+len);
  }
  hex[i]=0;GuLog("%s path=%s\n",Tag,hex);
}
static BOOLEAN DisplayCheck(VOID) {
  EFI_HANDLE *handles=NULL;UINTN count=0,physical=0,matched=0,others=0,targetGops=0;
  OTHER_DISPLAY snapshot[8];memset(snapshot,0,sizeof(snapshot));
  EFI_STATUS status=Gu.bs->LocateHandleBuffer(ByProtocol,&GopGuid,NULL,&count,&handles);
  if(status==EFI_NOT_FOUND && ExpectDetached)return OtherCount==0 && GuLogReady();
  if(status==EFI_NOT_FOUND && (!DisplaysLatched || OtherCount==0)){count=0;handles=NULL;status=EFI_SUCCESS;}
  if(EFI_ERROR(status) || count>128 || (count && !handles)){
    GuLog("GOP LocateHandleBuffer failed: status=%#llx count=%zu\n",(unsigned long long)status,(size_t)count);
    if(handles)GuFree(handles);return FALSE;
  }
  for(UINTN i=0;i<count;i++) {
    EFI_GRAPHICS_OUTPUT_PROTOCOL *g=NULL;EFI_DEVICE_PATH_PROTOCOL *path=NULL;
    status=Gu.bs->HandleProtocol(handles[i],&GopGuid,(VOID **)&g);
    if(EFI_ERROR(status) || !g || !g->Mode){GuLog("display substep=gop handle=%#zx status=%#llx\n",(size_t)handles[i],(unsigned long long)status);status=EFI_COMPROMISED_DATA;break;}
    if(!g->Mode->FrameBufferBase && !g->Mode->FrameBufferSize) {
      /* Count framebuffer-less GOP children of the target so matched==0 can be a
       * verified state instead of a blind pass. Resolution failures here remain
       * informational. */
      EFI_DEVICE_PATH_PROTOCOL *rpath=NULL;EFI_HANDLE rparent=NULL;
      EFI_STATUS rs=Gu.bs->HandleProtocol(handles[i],&PathGuid,(VOID **)&rpath);
      if(!EFI_ERROR(rs)&&rpath) {
        rs=Gu.bs->LocateDevicePath(&PciGuid,&rpath,&rparent);
        if(!EFI_ERROR(rs)&&rparent==Gu.handle)targetGops++;
      }
      continue;
    }
    physical++;
    status=Gu.bs->HandleProtocol(handles[i],&PathGuid,(VOID **)&path);
    if(EFI_ERROR(status) || !path){
      if(g->Mode->FrameBufferBase && g->Mode->FrameBufferSize && g->Mode->Info &&
         g->Mode->Info->PixelFormat<=PixelBlueGreenRedReserved8BitPerColor){
        GuLog("display virtual pathless gop skipped: handle=%#zx status=%#llx\n",(size_t)handles[i],(unsigned long long)status);
        physical--;status=EFI_SUCCESS;continue;
      }
      GuLog("display substep=path handle=%#zx status=%#llx\n",(size_t)handles[i],(unsigned long long)status);status=EFI_UNSUPPORTED;break;
    }
    PathLog("display gop handle",path);
    EFI_HANDLE parent=NULL;status=Gu.bs->LocateDevicePath(&PciGuid,&path,&parent);
    if(EFI_ERROR(status) || !parent){
      if(g->Mode->FrameBufferBase && g->Mode->FrameBufferSize && g->Mode->Info &&
         g->Mode->Info->PixelFormat<=PixelBlueGreenRedReserved8BitPerColor){
        GuLog("display virtual non-pci gop skipped: handle=%#zx status=%#llx\n",(size_t)handles[i],(unsigned long long)status);
        physical--;status=EFI_SUCCESS;continue;
      }
      GuLog("display substep=parent handle=%#zx status=%#llx\n",(size_t)handles[i],(unsigned long long)status);status=EFI_UNSUPPORTED;break;
    }
    GuLog("display gop[%zu] parent=%#zx target_handle=%#zx\n",i,(size_t)parent,(size_t)Gu.handle);
    if(parent==Gu.handle)targetGops++;
    if(!g->Mode->Info || g->Mode->SizeOfInfo<sizeof(*g->Mode->Info) ||
       !g->Mode->FrameBufferSize || !g->Mode->Info->VerticalResolution ||
       !g->Mode->Info->HorizontalResolution || g->Mode->Info->PixelFormat>PixelBlueGreenRedReserved8BitPerColor ||
       g->Mode->Info->PixelsPerScanLine<g->Mode->Info->HorizontalResolution ||
       (UINT64)g->Mode->Info->PixelsPerScanLine*g->Mode->Info->VerticalResolution>g->Mode->FrameBufferSize/4) {
      status=EFI_COMPROMISED_DATA;break;
    }
    if(parent==Gu.handle)matched++;
    else {
      EFI_PCI_IO_PROTOCOL *other=NULL;UINT32 id=0;
      status=Gu.bs->HandleProtocol(parent,&PciGuid,(VOID**)&other);
      if(EFI_ERROR(status) || !other || others>=8){GuLog("display substep=parent-pci parent=%#zx status=%#llx others=%zu\n",(size_t)parent,(unsigned long long)status,others);status=EFI_UNSUPPORTED;break;}
      status=other->Pci.Read(other,EfiPciIoWidthUint32,0,1,&id);
      /* Accept valid non-target display adapters (Intel/AMD/NVIDIA/ASPEED/Matrox on parent != Gu.handle)
       * while rejecting synthetic/invalid IDs. */
      UINT16 ven=(UINT16)(id&0xffffU);
      if(EFI_ERROR(status) || id==0x12348086U ||
         (ven!=0x8086U && ven!=0x1002U && ven!=0x10deU && ven!=0x1a03U && ven!=0x102bU)){status=EFI_UNSUPPORTED;break;}
      OTHER_DISPLAY *s=&snapshot[others++];
      s->handle=handles[i];s->parent=parent;s->gop=g;
      s->base=g->Mode->FrameBufferBase;s->size=g->Mode->FrameBufferSize;
      s->width=g->Mode->Info->HorizontalResolution;s->height=g->Mode->Info->VerticalResolution;
      s->stride=g->Mode->Info->PixelsPerScanLine;s->format=g->Mode->Info->PixelFormat;
    }
  }
  if(!EFI_ERROR(status)) {
    if(!DisplaysLatched && !ExpectDetached) {
      memcpy(OtherDisplays,snapshot,sizeof(snapshot));OtherCount=others;InitialTargetMatched=matched;DisplaysLatched=TRUE;
    } else {
      if(others!=OtherCount)status=EFI_COMPROMISED_DATA;
      for(UINTN i=0;i<others;i++) {
        BOOLEAN found=FALSE;
        for(UINTN j=0;j<OtherCount;j++)if(!memcmp(&snapshot[i],&OtherDisplays[j],sizeof(snapshot[i])))found=TRUE;
        if(!found)status=EFI_COMPROMISED_DATA;
      }
    }
  }
  GuFree(handles);
  GuLog("GOP handles=%zu physical=%zu target=%zu target_gops=%zu expect_detached=%u status=%#llx\n",count,(size_t)physical,(size_t)matched,(size_t)targetGops,
    ExpectDetached,(unsigned long long)status);
  /* matched>=1 encodes the reference machine's target display children. A headless
   * compute card whose target exposes no GOP children at all is a verified safe
   * state, not a missing prerequisite: accept matched==0 only when target_gops==0.
   * The independent-display snapshot and the ownership gating remain unchanged. */
  BOOLEAN target_ok = ExpectDetached ? (matched==0) :
    (matched<=8 && (DisplaysLatched ? matched==InitialTargetMatched : (matched>=1 || targetGops==0)));
  return !EFI_ERROR(status) && target_ok && GuLogReady();
}
#include "handoff.inc"
static EFI_STATUS ReadConfig(UINT32 *Config) {
  for(UINTN i=0;i<64;i++)if(EFI_ERROR(GuConfigRead(EfiPciIoWidthUint32,(UINT32)i*4,&Config[i]))) {
    GuLog("PCI config read failed: offset=%#x valid_bytes=%u; snapshot incomplete\n",(unsigned)(i*4),(unsigned)(i*4));
    return EFI_DEVICE_ERROR;
  }
  return EFI_SUCCESS;
}
static BOOLEAN ConfigsEqualModuloRw1c(const UINT32 A[64],const UINT32 B[64],UINT16 PcieCap) {
  UINT32 ca[64],cb[64];
  memcpy(ca,A,sizeof(ca));
  memcpy(cb,B,sizeof(cb));
  /* Mask volatile RW1C PCI_STATUS[15:11] and PCI_EXP_DEVSTA[3:0] error bits
     (transient OCuLink / PCIe correctable errors) while keeping TRPND and all
     Command/BAR/Cap bits strictly compared. */
  ca[1]&=~0xf8000000U;
  cb[1]&=~0xf8000000U;
  if(PcieCap>=0x40U && PcieCap+12U<=256U) {
    UINTN devsta_idx=(PcieCap+8U)/4U;
    ca[devsta_idx]&=~0x000f0000U;
    cb[devsta_idx]&=~0x000f0000U;
  }
  return memcmp(ca,cb,sizeof(ca))==0;
}
static EFI_STATUS ConfigCheck(BOOLEAN Save) {
  UINT32 config[64];GU_CAPS caps;UINTN segment,bus,device,function;
  EFI_STATUS status=Gu.pci->GetLocation(Gu.pci,&segment,&bus,&device,&function);
  GuLog("target location: status=%#llx\n",(unsigned long long)status);
  if(EFI_ERROR(status))return status;
  status=ReadConfig(config);if(EFI_ERROR(status))return status;
  BOOLEAN checked=GuCheckConfig(config,segment,bus,device,function,&caps);
  /* Validate discovered BAR/capability layout, then pin the whole snapshot.
   * Firmware-assigned MMIO addresses differ from the reference motherboard. */
  BOOLEAN class_ok=(config[2]==GU_BOARD_CLASS_REV) ||
    (((config[2]>>24)==0x03U) && ((((config[2]>>16)&0xffU)==0x00U) || (((config[2]>>16)&0xffU)==0x02U)) && (((config[2]&0xf0U)==0xa0U) || ((config[2]&0xf0U)==0xb0U)));
  BOOLEAN bme_ok=!Gu.owned || !(config[1]&4U);
  BOOLEAN valid=checked && class_ok && bme_ok &&
    !(config[4]&1U) && ((config[4]&6U)==0 || (config[4]&6U)==4) &&
    !(config[(caps.pcie+8)/4]&0x00200000U);
  BOOLEAN same=Save || ConfigsEqualModuloRw1c(config,InitialConfig,caps.pcie);
  if(Save || !valid || !same)ConfigLog(config);
  GuLog("target BDF=%zu:%zu:%zu.%zu checks=%u pm=%#x pcie=%#x msi=%#x msix=%#x\n",
    (size_t)segment,(size_t)bus,(size_t)device,(size_t)function,checked,
    (unsigned)caps.pm,(unsigned)caps.pcie,(unsigned)caps.msi,(unsigned)caps.msix);
  if(!valid)return EFI_UNSUPPORTED;
  if(!same)return EFI_NOT_READY;
  if(Save){
    memcpy(InitialConfig,config,sizeof(config));
    InitialBootBme=(config[1]&4U)!=0;
    InitialBootCommand=(UINT16)(config[1]&3U);
    if(Gu.bs->LocateProtocol && Gu.pci && Gu.pci->Attributes) {
      if(EFI_ERROR(Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationGet,0,&InitialPciAttributes)))InitialPciAttributes=0;
      GuLog("pre-claim PciIo attributes: mask=%#llx boot_cmd=%#x\n",(unsigned long long)InitialPciAttributes,InitialBootCommand);
    }
  }
  Gu.pm_cap=caps.pm;Gu.pcie_cap=caps.pcie;Gu.pcie_version=caps.pcie_version;Gu.msi_cap=caps.msi;Gu.msix_cap=caps.msix;
  return EFI_SUCCESS;
}
static EFI_STATUS RestoreDecode(VOID) {
  UINT32 current[64],normalized[64],after[64];UINTN segment,bus,device,function;
  if(!Gu.pci || !Gu.owned || !Gu.armed || !Gu.display_ok || Gu.started || Gu.allocations ||
    Gu.dma_count || Gu.fault || Gu.retained)return EFI_ACCESS_DENIED;
  EFI_STATUS status=Gu.pci->GetLocation(Gu.pci,&segment,&bus,&device,&function);
  if(EFI_ERROR(status))return status;
  status=ReadConfig(current);if(EFI_ERROR(status))return status;
  GuLogText("config before decode restore (256 valid bytes):\n");ConfigLog(current);
  if(!GuTargetConfig(current,segment,bus,device,function))return EFI_UNSUPPORTED;
  /* If DriverBinding->Stop() transitioned a headless/OCuLink GPU into D3hot, wake back to D0. */
  if(Gu.pm_cap>=0x40U && Gu.pm_cap+6U<=256U) {
    UINT16 pmcsr=0;
    if(!EFI_ERROR(GuConfigRead(EfiPciIoWidthUint16,(UINT32)Gu.pm_cap+4U,&pmcsr)) && (pmcsr&3U)!=0U) {
      UINT16 d0=(UINT16)(pmcsr&~3U);
      if(!EFI_ERROR(GuConfigWrite(EfiPciIoWidthUint16,(UINT32)Gu.pm_cap+4U,&d0))) {
        GuStall(10000);
        GuLog("decode restore PM wake: pm_cap=%#x pmcsr=%#x->%#x\n",(unsigned)Gu.pm_cap,(unsigned)pmcsr,(unsigned)d0);
        status=ReadConfig(current);if(EFI_ERROR(status))return status;
      }
    }
    if(Gu.fault)return EFI_DEVICE_ERROR;
  }
  if(InitialBootBme) {
    /* Motherboard BIOS / UEFI GOP had BME enabled while GOP was bound. Now that
       GOP is disconnected and we own the controller exclusively, ensure BME is
       disabled in both PciIo attributes and PCI Command before transaction start. */
    InitialConfig[1]&=(UINT32)~4U;
    if(Gu.pci->Attributes) {
      UINT64 cur_attr=0;
      if(!EFI_ERROR(Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationGet,0,&cur_attr)) &&
         (cur_attr&EFI_PCI_IO_ATTRIBUTE_BUS_MASTER)) {
        Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationDisable,EFI_PCI_IO_ATTRIBUTE_BUS_MASTER,NULL);
      }
    }
    EFI_STATUS clr=GuClearMaster();
    if(EFI_ERROR(clr))return clr;
    status=ReadConfig(current);if(EFI_ERROR(status))return status;
  }
  /* Stopping the NVIDIA UEFI GOP driver (including on headless OCuLink eGPUs)
     can update volatile PCI Status / PCIe Device Status / vendor scratch dwords
     while leaving BAR0..BAR5, ROM, and capabilities intact. Refresh non-BAR
     dwords in InitialConfig when structural config validation passes and BME=0. */
  {
    GU_CAPS post_caps;
    UINT32 temp_cfg[64];
    memcpy(temp_cfg,current,sizeof(temp_cfg));
    temp_cfg[1]|=(InitialConfig[1]&3U);
    BOOLEAN bars_match=(memcmp(&current[4],&InitialConfig[4],6*sizeof(UINT32))==0) &&
                       ((current[12]&~1U)==(InitialConfig[12]&~1U));
    if(bars_match && !(current[1]&4U) && GuCheckConfig(temp_cfg,segment,bus,device,function,&post_caps) &&
       post_caps.pm==Gu.pm_cap && post_caps.pcie==Gu.pcie_cap &&
       post_caps.msi==Gu.msi_cap && post_caps.msix==Gu.msix_cap) {
      UINT32 saved_cmd_lo=InitialConfig[1]&0x0000fffbU;
      for(UINTN k=0;k<64;k++) {
        if(k==0 || k==2 || k==3 || (k>=4 && k<=9) || k==11 || k==12)continue;
        InitialConfig[k]=current[k];
      }
      InitialConfig[1]=(current[1]&0xffff0000U)|saved_cmd_lo;
    }
  }
  UINT32 missing=InitialConfig[1]&~current[1]&3U;
  memcpy(normalized,current,sizeof(normalized));normalized[1]|=missing;
  /* Restore only cleared, previously enabled IO/MEM bits. Every other bit,
     including BME, status, BAR, ROM and PM/capability state must be unchanged. */
  if(!ConfigsEqualModuloRw1c(normalized,InitialConfig,Gu.pcie_cap)) {
    GuLogText("decode restore refused: config differs beyond cleared original IO/MEM bits\n");
    return EFI_UNSUPPORTED;
  }
  if(!missing){GuLogText("decode restore not needed\n");return EFI_SUCCESS;}
  if(!Gu.pci->Attributes)return EFI_UNSUPPORTED;
  UINT64 needed=(missing&1?EFI_PCI_IO_ATTRIBUTE_IO:0)|(missing&2?EFI_PCI_IO_ATTRIBUTE_MEMORY:0);
  UINT64 supported=0,attributes=0;
  status=Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationSupported,0,&supported);
  GuLog("decode supported attributes: status=%#llx mask=%#llx\n",(unsigned long long)status,(unsigned long long)supported);
  if(EFI_ERROR(status))return status;
  if((missing&1U) && !(supported&EFI_PCI_IO_ATTRIBUTE_IO) && (supported&EFI_PCI_IO_ATTRIBUTE_MEMORY)) {
    needed&=~EFI_PCI_IO_ATTRIBUTE_IO;
    missing&=~1U;
    InitialConfig[1]&=~1U;
    if(!missing){GuLogText("decode restore not needed (MMIO decode already active; root port has no IO aperture)\n");return EFI_SUCCESS;}
  }
  if((supported&needed)!=needed)return EFI_UNSUPPORTED;
  status=Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationGet,0,&attributes);
  GuLog("decode current attributes: status=%#llx mask=%#llx\n",(unsigned long long)status,(unsigned long long)attributes);
  if(EFI_ERROR(status))return status;
  GuLog("decode restore intent: saved_command=%#x current_command=%#x missing=%#x attributes=%#llx\n",
    InitialConfig[1]&0xffff,current[1]&0xffff,missing,(unsigned long long)needed);
  if(!GuLogReady() || Gu.fault)return EFI_DEVICE_ERROR;
  /* Never use EFI_PCI_DEVICE_ENABLE: it would also enable bus mastering. */
  EFI_STATUS enabled=Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationEnable,needed,NULL);
  GuLog("decode enable status=%#llx\n",(unsigned long long)enabled);
  if(!GuLogReady() || Gu.fault)return EFI_ERROR(enabled)?enabled:EFI_DEVICE_ERROR;
  /* Even an error may follow a partial hardware effect. Capture it if readable,
     but never turn an API error into success merely because readback matches. */
  status=ReadConfig(after);
  BOOLEAN matched=FALSE;
  if(!EFI_ERROR(status)) {
    GuLogText("config after decode restore (256 valid bytes):\n");ConfigLog(after);
    if(InitialBootBme && !EFI_ERROR(enabled) && (after[1]&2U) && !(after[1]&4U)) {
      InitialConfig[1]=after[1];
    }
    matched=ConfigsEqualModuloRw1c(after,InitialConfig,Gu.pcie_cap);GuLog("decode readback matched=%u\n",matched);
  }
  if(EFI_ERROR(enabled))return enabled;
  if(EFI_ERROR(status))return status;
  if(!GuLogReady() || Gu.fault)return EFI_DEVICE_ERROR;
  return matched?EFI_SUCCESS:EFI_COMPROMISED_DATA;
}
static VOID WakeMobileTargetBeforeCheck(UINT32 ClassRev) {
  /* On hybrid / MUXless laptops (3D controller 0x0302 or GU_IS_MOBILE_GPU),
     UEFI firmware may leave the discrete NVIDIA GPU in D1..D3hot or with
     Memory Space Decode (PCI_COMMAND bit 1) disabled when no GOP driver bound
     to the dGPU. Wake to D0 and enable MMIO decode before initial ConfigCheck. */
  if(!Gu.pci || (!GU_IS_MOBILE_GPU && (((ClassRev>>16)&0xffU)!=0x02U)))return;
  UINT32 st_cmd=0,cap_dword=0,bar0=0;
  if(EFI_ERROR(Gu.pci->Pci.Read(Gu.pci,EfiPciIoWidthUint32,0x04,1,&st_cmd)) ||
     EFI_ERROR(Gu.pci->Pci.Read(Gu.pci,EfiPciIoWidthUint32,0x34,1,&cap_dword)) ||
     EFI_ERROR(Gu.pci->Pci.Read(Gu.pci,EfiPciIoWidthUint32,0x10,1,&bar0)))return;
  if(((st_cmd>>16)&0x10U)!=0U) {
    UINT8 ptr=(UINT8)(cap_dword&0xfcU);
    for(UINTN step=0;step<48 && ptr>=0x40U;step++) {
      UINT32 hdr=0;
      if(EFI_ERROR(Gu.pci->Pci.Read(Gu.pci,EfiPciIoWidthUint32,ptr,1,&hdr)))break;
      if((hdr&0xffU)==0x01U) {
        UINT16 pmcsr=0;
        if(!EFI_ERROR(Gu.pci->Pci.Read(Gu.pci,EfiPciIoWidthUint16,(UINT32)ptr+4U,1,&pmcsr)) && (pmcsr&3U)!=0U) {
          UINT16 d0=(UINT16)(pmcsr&~3U);
          Gu.pci->Pci.Write(Gu.pci,EfiPciIoWidthUint16,(UINT32)ptr+4U,1,&d0);
          if(Gu.bs && Gu.bs->Stall)Gu.bs->Stall(10000);
          GuLog("laptop/hybrid dGPU PM wake: pm_cap=%#x pmcsr=%#x->%#x\n",(unsigned)ptr,(unsigned)pmcsr,(unsigned)d0);
        }
        break;
      }
      ptr=(UINT8)((hdr>>8)&0xfcU);
    }
  }
  UINT16 cmd=(UINT16)(st_cmd&0xffffU);
  if(!(cmd&2U) && (bar0&~0xfU)!=0U && bar0!=0xffffffffU) {
    if(Gu.pci->Attributes) {
      Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationEnable,EFI_PCI_IO_ATTRIBUTE_MEMORY,NULL);
    }
    UINT16 after_cmd=0;
    if(!EFI_ERROR(Gu.pci->Pci.Read(Gu.pci,EfiPciIoWidthUint16,0x04,1,&after_cmd)) && !(after_cmd&2U)) {
      UINT16 new_cmd=(UINT16)(after_cmd|2U);
      Gu.pci->Pci.Write(Gu.pci,EfiPciIoWidthUint16,0x04,1,&new_cmd);
      Gu.pci->Pci.Read(Gu.pci,EfiPciIoWidthUint16,0x04,1,&after_cmd);
    }
    GuLog("laptop/hybrid dGPU MMIO decode wake: cmd=%#x->%#x\n",(unsigned)cmd,(unsigned)after_cmd);
  }
}
static EFI_STATUS FindTarget(VOID) {
  EFI_HANDLE *handles=NULL;UINTN count=0,found=0;UINT32 target_class_rev=0;
  EFI_STATUS status=Gu.bs->LocateHandleBuffer(ByProtocol,&PciGuid,NULL,&count,&handles);
  GuLog("PCI enumeration: status=%#llx handles=%zu\n",(unsigned long long)status,(size_t)count);
  /* LocateHandleBuffer supplies a pool-backed array sized to Count, across
   * all PCI root bridges. There is no fixed local handle array to overflow. */
  if(EFI_ERROR(status) || !handles || !count){if(handles)GuFree(handles);return EFI_NOT_FOUND;}
  for(UINTN i=0;i<count;i++) {
    EFI_PCI_IO_PROTOCOL *pci=NULL;UINT32 id=0;
    status=Gu.bs->HandleProtocol(handles[i],&PciGuid,(VOID **)&pci);
    if(!EFI_ERROR(status) && pci)status=pci->Pci.Read(pci,EfiPciIoWidthUint32,0,1,&id);
    if(EFI_ERROR(status) || !pci){GuLog("PCI scan failed: index=%zu status=%#llx\n",(size_t)i,(unsigned long long)status);status=EFI_DEVICE_ERROR;break;}
    if((id&0xffffU)==0x10deU) {
      UINT32 subsys=0,class_rev=0;UINTN seg=0,bus=0,dev=0,func=0;
      EFI_STATUS ls=pci->GetLocation(pci,&seg,&bus,&dev,&func);
      EFI_STATUS ss=pci->Pci.Read(pci,EfiPciIoWidthUint32,0x2c,1,&subsys);
      EFI_STATUS cs=pci->Pci.Read(pci,EfiPciIoWidthUint32,0x08,1,&class_rev);
      if(EFI_ERROR(ls) || EFI_ERROR(ss) || EFI_ERROR(cs)){status=EFI_DEVICE_ERROR;break;}
      if(id==GU_BOARD_ID && seg==GU_BOARD_SEGMENT && bus==GU_BOARD_BUS && dev==GU_BOARD_DEVICE &&
         func==GU_BOARD_FUNCTION && GuSubsysMatches(subsys)) {
        found++;Gu.handle=handles[i];Gu.pci=pci;target_class_rev=class_rev;
      } else if((class_rev>>24)==0x03U || id==GU_BOARD_ID) {
        GuLog("PCI non-target candidate skipped: BDF=%zu:%zu:%zu.%zu id=%#x subsys=%#x (expected BDF=%u:%u:%u.%u id=%#x subsys=%#x alt=%#x)\n",
          (size_t)seg,(size_t)bus,(size_t)dev,(size_t)func,id,subsys,
          (unsigned)GU_BOARD_SEGMENT,(unsigned)GU_BOARD_BUS,(unsigned)GU_BOARD_DEVICE,(unsigned)GU_BOARD_FUNCTION,
          (unsigned)GU_BOARD_ID,(unsigned)GU_BOARD_SUBSYSTEM,(unsigned)GU_BOARD_SUBSYSTEM_ALT);
      }
    }
  }
  GuFree(handles);GuLog("PCI target matches=%zu status=%#llx\n",(size_t)found,(unsigned long long)status);
  if(EFI_ERROR(status) || found!=1)return EFI_UNSUPPORTED;
  WakeMobileTargetBeforeCheck(target_class_rev);
  return ConfigCheck(TRUE);
}
static EFI_STATUS BarCheck(VOID) {
  EFI_ACPI_ADDRESS_SPACE_DESCRIPTOR *r=NULL;
  EFI_STATUS status=Gu.pci->GetBarAttributes(Gu.pci,0,NULL,(VOID **)&r);
  GuLog("bar0 query: status=%#llx\n",(unsigned long long)status);
  if(!EFI_ERROR(status)) {
    if(r && r->Desc==ACPI_ADDRESS_SPACE_DESCRIPTOR && r->Len==sizeof(*r)-3)
      GuLog("bar0 descriptor: type=%u granularity=%llu min=%#llx max=%#llx length=%#llx translation=%#llx\n",
        (unsigned)r->ResType,(unsigned long long)r->AddrSpaceGranularity,(unsigned long long)r->AddrRangeMin,
        (unsigned long long)r->AddrRangeMax,(unsigned long long)r->AddrLen,(unsigned long long)r->AddrTranslationOffset);
    if(!r || r->Desc!=ACPI_ADDRESS_SPACE_DESCRIPTOR || r->Len!=sizeof(*r)-3 || r->ResType!=0 ||
      !r->AddrRangeMin || (r->AddrRangeMin&0xffffff) || r->AddrLen!=0x1000000 || r->AddrTranslationOffset ||
      r->AddrRangeMin!=((UINT64)(InitialConfig[4]&~15U) | (((InitialConfig[4]&6U)==4)?((UINT64)InitialConfig[5]<<32):0)) ||
      /* UEFI describes an inclusive end; pinned EDK2 PciBusDxe instead returns
         PciBar.Alignment. Both representations describe this exact 16 MiB BAR. */
      (r->AddrRangeMax!=r->AddrRangeMin+0xffffff && r->AddrRangeMax!=0x00ffffff) ||
      (r->AddrSpaceGranularity!=32 && r->AddrSpaceGranularity!=64) || ((UINT8 *)(r+1))[0]!=ACPI_END_TAG_DESCRIPTOR)status=EFI_UNSUPPORTED;
    else {
      UINT8 *raw=(UINT8 *)r,sum=0;
      for(UINTN i=0;i<sizeof(*r)+2;i++)sum=(UINT8)(sum+raw[i]);
      if(raw[sizeof(*r)+1] && sum)status=EFI_COMPROMISED_DATA;
      else {Gu.bar_base=r->AddrRangeMin;Gu.bar_size=r->AddrLen;}
    }
  }
  if(r)GuFree(r);return status;
}
static EFI_STATUS ColdCheck(VOID) {
  UINT32 chip=GuRead32(0);GuLog("chip: actual=%#x expected=%#x\n",chip,GU_BOARD_CHIP);
  if(!GuValidArchChip(chip) || (LatchedChip && chip!=LatchedChip)) {
    if(!Gu.fault && (chip==0xffffffffU || GuInaccessible32(chip))) {
      GuLog("laptop/hybrid diagnostic: BAR0 PMC_BOOT_0=%#x unreadable (dGPU in D3cold or unpowered). Switch laptop MUX to dGPU/Ultimate mode or connect an external display to the dGPU port.\n",chip);
    }
    return EFI_UNSUPPORTED;
  }
  LatchedChip=chip;
  struct gpu_unlock_gfw_sample s={.config_ok=true,.plm=GuRead32(GU_GFW_PLM_OFFSET),
    .boot=GuRead32(GU_GFW_BOOT_OFFSET),.cpuctl=GuRead32(GU_GFW_CPUCTL_OFFSET)};
  UINT32 hi=GuRead32(0x1fa828),plm=GuRead32(GU_FEAT_PLM_OFFSET),ss0=GuRead32(GU_FEAT_SS0_OFFSET),ss1=GuRead32(GU_FEAT_SS1_OFFSET);
  GuLog("cold state: chip=%#x plm=%#x gfw=%#x/%#x/%#x WPR2_HI=%#x SS0=%#x SS1=%#x\n",
    chip,plm,s.plm,s.boot,s.cpuctl,hi,ss0,ss1);
#if defined(GU_ARCH_TURING) && GU_ARCH_TURING
  UINT32 vram=0;
  {
    UINT32 cap=GuRead32(GU_TU102_LOCAL_MEM_RANGE_OFFSET);
    if(!Gu.fault && !GuInaccessible32(cap)) {
      vram=((cap>>4)&63U)<<(cap&15U);
      if(cap&(1U<<30))vram=(vram/16U)*15U;
    }
  }
#else
  UINT32 wpr_cfg=GuRead32(0x1fa7cc),fbpa=GuRead32(0x9a0148),wpr=GuRead32(0x1fa7c4);
  GuLog("cold PLMs: WPR_CFG=%#x FBPA=%#x WPR=%#x FEAT=%#x\n",wpr_cfg,fbpa,wpr,plm);
  /* Diagnostic reads requested for RUN07 follow-up. The meaning/bit map of
     0x823b00 is unverified on AD103: do not decode it or write it.
     0x8403c4 is the reset-PLM candidate at the standard Falcon +0x3c4.
     Neither raw value is a new execution gate. Transport faults still latch. */
  UINT32 source_raw=GuRead32(0x823b00),reset_plm=GuRead32(0x8403c4);
  GuLog("cold diagnostic: reg=0x823b00 name=SOURCE_ENABLE_CANDIDATE_RAW value=%#x decoded=0\n",source_raw);
  GuLog("cold diagnostic: reg=0x8403c4 name=RESET_PLM_CANDIDATE_RAW value=%#x decoded=0\n",reset_plm);
  UINT32 vram=GuRead32(0x1183a4);
#endif
  GU_COLD_STATE cold_class=GuClassifyColdState(plm,ss0,ss1,hi);
  GuLog("VRAM register=%#x (%u MiB); accepted=[%#x..%#x] MiB; cold_class=%u; layout uses actual register\n",
    vram,vram,(unsigned)GU_VRAM_MIN_MIB,(unsigned)GU_VRAM_MAX_MIB,(unsigned)cold_class);
  if(Gu.fault || gpu_unlock_gfw_assess(&s) || cold_class!=GU_COLD_OK ||
    vram<GU_VRAM_MIN_MIB || vram>GU_VRAM_MAX_MIB)return EFI_NOT_READY;
  return Gu.fault?EFI_DEVICE_ERROR:EFI_SUCCESS;
}
static VOID LogHash(const char *Name,const VOID *Data,UINTN Bytes) {
  static const char digits[]="0123456789abcdef";
  UINT8 digest[32];char hex[65];GuSha256(Data,Bytes,digest);
  for(UINTN i=0;i<32;i++){hex[2*i]=digits[digest[i]>>4];hex[2*i+1]=digits[digest[i]&15];}
  hex[64]=0;GuLog("%s bytes=%zu SHA256=%s\n",Name,(size_t)Bytes,hex);
}
static UINT8 LatchedPromDigest[32];
static UINTN LatchedPromSpanBytes;
static BOOLEAN PromDigestLatched;
BOOLEAN GuVerifyPreparedPromSpan(const VOID *Prom, UINTN SpanBytes) {
  if(!Prom || !PromDigestLatched || SpanBytes!=LatchedPromSpanBytes)return FALSE;
  UINT8 digest[32];GuSha256(Prom,SpanBytes,digest);
  return !memcmp(LatchedPromDigest,digest,32);
}
static EFI_STATUS PromCheck(VOID) {
  BOOLEAN auto_rom=!strcmp(GU_UEFI_ROM_SHA256,"AUTO");
  if(!auto_rom) {
    if(!Gu.pci->RomImage || Gu.pci->RomSize!=GU_UEFI_ROM_BYTES ||
       !GuHashMatches(Gu.pci->RomImage,GU_UEFI_ROM_BYTES,GU_UEFI_ROM_SHA256))return EFI_CRC_ERROR;
  } else {
    GuLog("PCI OptionROM diagnostic (policy=AUTO): RomImage_present=%u RomSize=%#llx\n",
      (unsigned)(Gu.pci->RomImage!=NULL),(unsigned long long)Gu.pci->RomSize);
  }
  VOID *prom=GuAlloc(1048576);if(!prom)return EFI_OUT_OF_RESOURCES;
  GuCopyFromIo(prom,(VOID *)(UINTN)(Gu.bar_base+GU_PROM_BAR_OFFSET),1048576);
  BOOLEAN auto_prom=!strcmp(GU_PROM_VIEW_SHA256,"AUTO");
  BOOLEAN good=FALSE;
  UINTN parse_limit=auto_prom?1048576U:GU_PROM_VIEW_BYTES;
  struct gpu_unlock_fwsec fw={0};UINT32 dmem_transfer=0;
  if(!Gu.fault && (auto_prom || GuHashMatches(prom,GU_PROM_VIEW_BYTES,GU_PROM_VIEW_SHA256))) {
    int fw_ret=gpu_unlock_vbios_fwsec(prom,parse_limit,&fw);
    if(!fw_ret && fw.engine_mask==0x400 && fw.ucode_id==9 &&
       !gpu_unlock_fwsec_dmem_transfer(&fw,&dmem_transfer) &&
       fw.image_size>0 && fw.image_off+fw.image_size<=parse_limit) {
      BOOLEAN sig_ok=FALSE;
      if(fw.sig_count>0) {
        UINT32 fuse_raw=GuRead32(0x008241c0U+(fw.ucode_id-1U)*4U);
        UINT32 fuse_ver=gpu_unlock_fuse_version(fuse_raw),sig_at=0;
        sig_ok=!Gu.fault &&
               !gpu_unlock_fwsec_sig_offset(fw.sig_versions,fuse_ver,384U,&sig_at) &&
               sig_at+384U<=fw.sig_bytes &&
               fw.sig_off+sig_at+384U<=parse_limit;
      } else {
        sig_ok=!Gu.fault;
      }
      BOOLEAN patch_ok=FALSE;
      if(sig_ok) {
        VOID *scratch=GuAlloc(fw.image_size);
        if(scratch) {
          memcpy(scratch,(const UINT8 *)prom+fw.image_off,fw.image_size);
          patch_ok=(gpu_unlock_fwsec_patch_frts(scratch,&fw,0x100000ULL)==0);
          GuFree(scratch);
        }
      }
      if(patch_ok) {
        UINTN span_bytes=fw.image_off+fw.image_size;
        UINT8 digest[32];GuSha256(prom,span_bytes,digest);
        if(!PromDigestLatched) {
          memcpy(LatchedPromDigest,digest,32);LatchedPromSpanBytes=span_bytes;PromDigestLatched=TRUE;good=TRUE;
        } else {
          good=(LatchedPromSpanBytes==span_bytes) && !memcmp(LatchedPromDigest,digest,32);
        }
      }
    }
  }
  GuLog("PCI RomImage policy=%s; PROM read width=32 io_fault=%u\n",GU_UEFI_ROM_SHA256,(unsigned)Gu.fault);
  LogHash("live PROM",prom,1048576);
  LogHash("PROM verified view [0,0xd6c00)",prom,GU_PROM_VIEW_BYTES);
  GuLog("live PROM view hash matched=%u bar_offset=%#x bytes=%#x expected=%s\n",
    (unsigned)good,GU_PROM_BAR_OFFSET,GU_PROM_VIEW_BYTES,GU_PROM_VIEW_SHA256);
  if(!good) {
    UINT32 *p=prom;
    GuLog("PROM prefix: %08x %08x %08x %08x %08x %08x %08x %08x\n",p[0],p[1],p[2],p[3],p[4],p[5],p[6],p[7]);
    LogHash("PROM UEFI slice +0",prom,0x24a00);
    LogHash("PROM FWSEC slice",(UINT8 *)prom+0x44000,0x10000);
    EFI_STATUS saved=GuSavePromDump(prom,1048576);
    GuLog("PROM.BIN save status=%#llx bytes=1048576 complete_read=%u; mismatch remains blocking\n",
      (unsigned long long)saved,(unsigned)!Gu.fault);
  }
  GuFree(prom);return good?EFI_SUCCESS:Gu.fault?EFI_DEVICE_ERROR:EFI_CRC_ERROR;
}
static EFI_STATUS Arm(VOID) {
  if(!Table->ConIn || !Table->ConIn->Reset || !Table->ConIn->ReadKeyStroke)return EFI_UNSUPPORTED;
  EFI_STATUS status=Table->ConIn->Reset(Table->ConIn,FALSE);if(EFI_ERROR(status))return status;
  GuConsole("\n========================================================================\n");
  GuLogText("[STAGE 2/3] READY: NVIDIA GPU TENSOR UNLOCK / UEFI PRE-BOOT / Windows preloaded.\n");
  if(PendingOwner.agent)GuLogText("U will release the RTX firmware driver, restore verified access settings if needed, then attempt WPR_CFG -> FBPA -> WPR -> FEAT in ONE SEC2 launch, then SS0/SS1 if required gates pass; log mismatches and recover.\n");
#if KOH_UNATTENDED_AUTOFIRE
  GuLogText("Press U once to start now. Auto-attempt after 30s unless you press Esc to skip today. One SEC2 fire, then selectors/FLR/Windows on full success. The last frame may remain visible. Power OFF on STOP.\n");
#else
  GuLogText("Press U once within 30s to start now (or press Esc / wait 30s to cancel safely without hardware changes). One SEC2 fire, then selectors/FLR/Windows on full success. Power OFF on STOP.\n");
#endif
  GuConsole("========================================================================\n");
  GuCheckpointReport();
  if(!GuLogReady())return EFI_DEVICE_ERROR;
  UINTN total_ticks=KOH_AUTOCONFIRM_MS/100;
  for(UINTN i=0;i<total_ticks;i++) {
    if((i%10)==0) {
      UINTN rem_sec=(total_ticks-i)/10;
      char timer_line[]=">>> WAITING FOR KEY: Press [U] to start unlock or [Esc] to cancel [ 00s ]   \r";
      timer_line[68]=(char)('0'+(rem_sec/10)%10);
      timer_line[69]=(char)('0'+(rem_sec%10));
      GuConsole(timer_line);
    }
    EFI_INPUT_KEY key;status=Table->ConIn->ReadKeyStroke(Table->ConIn,&key);
    if(!EFI_ERROR(status)) {
      if(key.ScanCode==0x17 || key.UnicodeChar==27) {
        GuConsole("\n>>> [ESC PRESSED] Cancelled safely by user without hardware changes.\n");
        return EFI_ABORTED;
      }
      if(key.UnicodeChar=='u' || key.UnicodeChar=='U' || key.UnicodeChar==0x0433 || key.UnicodeChar==0x0413 || key.UnicodeChar=='\r' || key.UnicodeChar=='\n' || key.UnicodeChar==' ' || key.UnicodeChar=='y' || key.UnicodeChar=='Y') {
        GuConsole("\n========================================================================\n");
        GuLogText(">>> [KEY 'U' ACCEPTED] STARTING HARDWARE UNLOCK & PCIe FLR (2-5s)...\n");
        GuConsole("[STAGE 3/3] Screen will freeze briefly while UEFI display driver disconnects.\n");
        GuConsole("            Do NOT press keys or power off -- Windows boots automatically!\n");
        GuConsole("========================================================================\n");
        GuCheckpointReport();
        return EFI_SUCCESS;
      }
    } else if(status!=EFI_NOT_READY)return status;
    GuStall(100000);
  }
#if KOH_UNATTENDED_AUTOFIRE
  GuConsole("\n");
  GuLogText("No key pressed: unattended auto-attempt starting now (confirmation=unattended).\n");
  GuCheckpointReport();
  return EFI_SUCCESS;
#else
  GuConsole("\n");
  GuLogText("No key pressed within confirmation window: safe timeout abort without hardware changes (confirmation=manual).\n");
  GuCheckpointReport();
  return EFI_TIMEOUT;
#endif
}
static VOID PausePreflightFailure(VOID) {
  if(GuScreenDetached || DriverReleased || Gu.started || !Table->ConIn || !Table->ConIn->ReadKeyStroke)return;
  if(Table->ConIn->Reset)Table->ConIn->Reset(Table->ConIn,FALSE);
  GuConsole("Preflight stopped before unlock. See the FINAL stage above and REPORT.TXT.\n");
  GuConsole("Press Enter or Esc to return to firmware; automatic return in 60 seconds. U cannot start an attempt here.\n");
  for(UINTN i=0;i<600;i++) {
    EFI_INPUT_KEY key;EFI_STATUS s=Table->ConIn->ReadKeyStroke(Table->ConIn,&key);
    if(!EFI_ERROR(s) && (key.ScanCode==0x17 || key.UnicodeChar==27 || key.UnicodeChar=='\r'))break;
    if(EFI_ERROR(s) && s!=EFI_NOT_READY)break;
    Gu.bs->Stall(100000);
  }
}
static VOID Halt(VOID) {
  GuRestoreUpstreamBridgeMaster();
  GuLogText("STOP: cleanup cannot be proven. Resources remain reserved.\nPOWER OFF using the physical power button; do not continue to Windows.\n");
  GuCloseLogForHalt();
  Gu.retained=TRUE;
  /* No ResetSystem, ExitBootServices, retry, protocol close or memory release. */
  for(;;)Gu.bs->Stall(1000000);
}
static VOID LogContainment(VOID) {
  /* Called only after any TPL_NOTIFY containment section has ended. */
  GuLog("BME containment: attribute_status=%#llx hardware_status=%#llx command=%#x cached=%#llx pending=%u\n",
    (unsigned long long)Gu.master_attribute_status,(unsigned long long)Gu.master_hardware_status,
    Gu.master_last_command,(unsigned long long)Gu.master_last_attributes,Gu.master_attributes_pending);
}
static VOID ReleaseHalt(EFI_STATUS Status,BOOLEAN Attempted) {
  /* A failed claim may follow interface removal/replacement during logging.
     Resolve, validate and clear BME without a callback window or stale access. */
  EFI_TPL old=Gu.bs->RaiseTPL(TPL_NOTIFY);
  EFI_STATUS refreshed=GuRefreshTargetPci();
  EFI_STATUS contained=EFI_ERROR(refreshed)?refreshed:GuClearMaster();
  Gu.bs->RestoreTPL(old);
  GuRestoreUpstreamBridgeMaster();
  LogContainment();
  GuLog("FINAL status=%#llx stage=%s attempted=%u driver_release=1 clean=0 containment=%#llx pci_available=%u\n",
    (unsigned long long)Status,Stage,Attempted,(unsigned long long)contained,(unsigned)(Gu.pci!=NULL));
  Halt();
}
EFI_STATUS EFIAPI EfiMain(EFI_HANDLE Image,EFI_SYSTEM_TABLE *St) {
#ifndef KOH_ENABLE_EXPERIMENT
  (void)Image;(void)St;return EFI_UNSUPPORTED;
#endif
  if(!St || !St->BootServices || !St->RuntimeServices)return EFI_INVALID_PARAMETER;
  WindowsImage=NULL;WindowsVolume=NULL;
#if defined(GU_CHAIN_STAGE2) && GU_CHAIN_STAGE2
  Stage2Image=NULL;Stage2DevicePath=NULL;
#endif
  WindowsDevicePath=NULL;GuScreenDetached=FALSE;ExpectDetached=FALSE;DriverReleased=FALSE;PromDigestLatched=FALSE;LatchedPromSpanBytes=0;InitialTargetMatched=0;LatchedChip=0;InitialBootBme=FALSE;InitialBootCommand=0;InitialPciAttributes=0;
  DisplaysLatched=FALSE;OtherCount=0;memset(OtherDisplays,0,sizeof(OtherDisplays));
  Table=St;GuInit(St->BootServices,NULL);Gu.image=Image;Gu.display_check=DisplayCheck;Gu.verify_prom_span=GuVerifyPreparedPromSpan;
  memset(&PendingOwner,0,sizeof(PendingOwner));
  Stage="usb-log";EFI_STATUS status=GuIoOpen(Image,St);BOOLEAN attempted=FALSE,release_attempted=FALSE;
  if(EFI_ERROR(status))goto finish;
  UINT8 secure=0xff;UINTN bytes=1;
  Stage="secure-boot";
  status=St->RuntimeServices->GetVariable(L"SecureBoot",&GlobalGuid,NULL,&bytes,&secure);
  if(status==EFI_NOT_FOUND || status==EFI_UNSUPPORTED) {
    /* UEFI Spec 32.3: platforms without a SecureBoot variable (e.g. X99 / older AMI BIOSes)
       do not implement Secure Boot (secure = 0). */
    secure=0;bytes=1;status=EFI_SUCCESS;
  }
  if(EFI_ERROR(status) || bytes!=1 || secure>1){status=EFI_SECURITY_VIOLATION;goto finish;}
  if(secure) {
    UINT8 setup=0xff;bytes=1;
    status=St->RuntimeServices->GetVariable(L"SetupMode",&GlobalGuid,NULL,&bytes,&setup);
    if(EFI_ERROR(status) || bytes!=1 || setup!=0){status=EFI_SECURITY_VIOLATION;goto finish;}
  }
  /* Firmware authenticates this signed image before entry; never override
   * LoadImage authentication or alter PK/KEK/db/dbx here. */
  GuLog("boot policy: secure_boot=%u firmware_authentication_not_overridden=1\n",secure);
  status=Step(status);if(EFI_ERROR(status))goto finish;
  Stage="watchdog";status=Step(Gu.bs->SetWatchdogTimer(0,0,0,NULL));if(EFI_ERROR(status))goto finish;
  if(KOH_INTERNAL_DISK_MODE && GuAttemptFlagPresent()) {
    Stage="attempt-guard";
    GuLogText("[SAFEGUARD] ATTEMPT.FLG found from an incomplete previous boot. Skipping unlock and booting Windows directly.\n");
    GuLogText("Delete \\GPU-UNLOCK\\ATTEMPT.FLG or use the UI button after checking REPORT.TXT to re-enable auto-unlock.\n");
    GuConsole("Press any key within 5s or wait to boot Windows...\n");
    for(UINTN w=0;w<50 && Table->ConIn && Table->ConIn->ReadKeyStroke;w++) {
      EFI_INPUT_KEY k;if(!EFI_ERROR(Table->ConIn->ReadKeyStroke(Table->ConIn,&k)))break;
      Gu.bs->Stall(100000);
    }
    status=PreloadWindows();
    if(!EFI_ERROR(status) && WindowsImage) {
      GuIoClose();
      UINTN bytes=0;CHAR16 *data=NULL;
      status=Gu.bs->StartImage(WindowsImage,&bytes,&data);
      if(data)GuFree(data);
    }
    if(WindowsImage)Gu.bs->UnloadImage(WindowsImage);
    GuFree(WindowsDevicePath);WindowsDevicePath=NULL;
    GuIoClose();
    return status;
  }
  Stage="target";status=Step(FindTarget());if(EFI_ERROR(status))goto finish;
  EFI_STATUS preflight_error=EFI_SUCCESS;const char *failed_stage=NULL;
#define COLLECT() do { status=Step(status); if(EFI_ERROR(status) && !EFI_ERROR(preflight_error)) { preflight_error=status;failed_stage=Stage; } } while(0)
  Stage="display";Gu.display_ok=DisplayCheck();status=Gu.display_ok?EFI_SUCCESS:EFI_UNSUPPORTED;COLLECT();
  Stage="ownership";BOOLEAN already_exclusive=FALSE;status=GuClaimController();
  if(!EFI_ERROR(status)) {
    already_exclusive=TRUE;
    GuLogText("Exclusive ownership claimed directly (mode=already_exclusive).\n");
  } else if(status==EFI_ACCESS_DENIED) {
    status=GuFindReleaseOwner(St,&PendingOwner,TRUE);
    if(!EFI_ERROR(status))GuLogText("Exclusive ownership deferred until manual U and explicit driver release.\n");
  }
  if(!EFI_ERROR(status) && !already_exclusive && !PendingOwner.agent)status=EFI_UNSUPPORTED;
  COLLECT();
  Stage="config-recheck";status=ConfigCheck(FALSE);COLLECT();
  Stage="bar0";status=BarCheck();BOOLEAN bar_valid=!EFI_ERROR(status);COLLECT();
  if(bar_valid && !Gu.fault) {
    Stage="cold-state";status=ColdCheck();COLLECT();
    if(!Gu.fault){Stage="prom";status=PromCheck();COLLECT();}
  } else GuLogText("SKIP cold-state/PROM: valid BAR access prerequisite unavailable\n");
  Stage="assets";status=GuLoadAssets();COLLECT();
  Stage="windows-preload";status=PreloadWindows();COLLECT();
#if defined(GU_CHAIN_STAGE2) && GU_CHAIN_STAGE2
  Stage="stage2-preload";status=PreloadStage2();COLLECT();
#endif
  if(EFI_ERROR(preflight_error)) {
    GuLogText("All independent preflight checks completed; no driver release or firmware execution.\n");
    status=preflight_error;Stage=failed_stage;goto finish;
  }
#undef COLLECT
  Stage="arming";status=Step(Arm());if(EFI_ERROR(status))goto finish;
  Stage="armed-config";status=Step(ConfigCheck(FALSE));if(EFI_ERROR(status))goto finish;
  Stage="armed-display";Gu.display_ok=DisplayCheck();status=Step(Gu.display_ok?EFI_SUCCESS:EFI_UNSUPPORTED);if(EFI_ERROR(status))goto finish;
  Stage="armed-cold-state";status=Step(ColdCheck());if(EFI_ERROR(status))goto finish;
  if(KOH_INTERNAL_DISK_MODE) {
    Stage="attempt-flag";status=Step(GuAttemptFlagSet());if(EFI_ERROR(status))goto finish;
  }
  if(PendingOwner.agent) {
    GU_RELEASE_OWNER current;
    Stage="owner-recheck";
    GuLogText("Manual U confirmed: release RTX firmware driver once, then revalidate.\n");
    GuCheckpointReport();
    if(!GuLogReady()){status=EFI_DEVICE_ERROR;goto finish;}
    /* Durable intent precedes the last owner snapshot. No file IO between a
       successful final comparison and DisconnectController. */
    status=GuFindReleaseOwner(St,&current,FALSE);
    if(!EFI_ERROR(status) && !GuSameReleaseOwner(&PendingOwner,&current))status=EFI_ABORTED;
    if(EFI_ERROR(status)){status=Step(status);goto finish;}
    EFI_PCI_IO_PROTOCOL *prior=Gu.pci;
    Stage="driver-release";release_attempted=TRUE;DriverReleased=TRUE;Gu.armed=TRUE;Gu.pci=NULL;
    GuScreenDetached=(InitialTargetMatched>0 || PendingOwner.child_count>0 || OtherCount==0);
    ExpectDetached=TRUE;
    EFI_STATUS released=Gu.bs->DisconnectController(Gu.handle,current.agent,NULL);
    EFI_TPL refresh_tpl=Gu.bs->RaiseTPL(TPL_NOTIFY);
    EFI_STATUS refreshed=GuRefreshTargetPci();
    Gu.bs->RestoreTPL(refresh_tpl);
    GuLog("driver release: status=%#llx refresh=%#llx same_pci=%u\n",
      (unsigned long long)released,(unsigned long long)refreshed,(unsigned)(Gu.pci==prior));
    status=Step(EFI_ERROR(released)?released:EFI_ERROR(refreshed)?refreshed:Gu.pci!=prior?EFI_COMPROMISED_DATA:EFI_SUCCESS);
    if(EFI_ERROR(status))goto finish;
    Stage="ownership-after-release";status=Step(GuClaimController());if(EFI_ERROR(status))goto finish;
    Stage="display-after-release";Gu.display_ok=DisplayCheck();status=Step(Gu.display_ok?EFI_SUCCESS:EFI_UNSUPPORTED);if(EFI_ERROR(status))goto finish;
    Stage="decode-after-release";status=Step(RestoreDecode());if(EFI_ERROR(status))goto finish;
    GuCheckpointReport();
    if(!GuLogReady()){status=EFI_DEVICE_ERROR;goto finish;}
    Stage="config-after-release";status=Step(ConfigCheck(FALSE));if(EFI_ERROR(status))goto finish;
    Stage="bar0-after-release";status=Step(BarCheck());if(EFI_ERROR(status))goto finish;
    Stage="cold-after-release";status=Step(ColdCheck());if(EFI_ERROR(status))goto finish;
    Stage="prom-after-release";status=Step(PromCheck());if(EFI_ERROR(status))goto finish;
  } else if(already_exclusive && InitialBootBme) {
    Stage="decode-after-release";
    InitialConfig[1]&=(UINT32)~4U;
    if(Gu.pci->Attributes) {
      UINT64 cur_attr=0;
      if(!EFI_ERROR(Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationGet,0,&cur_attr)) &&
         (cur_attr&EFI_PCI_IO_ATTRIBUTE_BUS_MASTER)) {
        Gu.pci->Attributes(Gu.pci,EfiPciIoAttributeOperationDisable,EFI_PCI_IO_ATTRIBUTE_BUS_MASTER,NULL);
      }
    }
    status=Step(GuClearMaster());if(EFI_ERROR(status))goto finish;
    Stage="config-after-release";status=Step(ConfigCheck(FALSE));if(EFI_ERROR(status))goto finish;
  }
  GuEnsureUpstreamBridgeMaster();
  GuLogText("ARMED: one transaction is starting. Do not reset or remove the USB.\n");
  GuCheckpointReport();
  if(!GuLogReady()){status=EFI_DEVICE_ERROR;goto finish;}
  Stage="transaction";Gu.armed=TRUE;attempted=TRUE;
  UINT64 mask=0xffffffffULL;
  struct pci_dev device={.dev={.dma_mask=&mask,.coherent_dma_mask=0xffffffffULL},.pm_cap=Gu.pm_cap,.refs=1};
  struct gpu_unlock_610_shared shared={0};
  int result=gpu_unlock_610_load_shared(&device,&shared);
  if(!result)result=gpu_unlock_610_unlock(&device,&shared);
  /* Also covers failures before GuStarted, including BME-enable readback. */
  EFI_STATUS contained=GuClearMaster();
  GuRestoreUpstreamBridgeMaster();
  LogContainment();
  GuLog("transaction result=%d containment=%#llx started=%u quiesced=%u fault=%u retained=%u maps=%u FLR=%u\n",
    result,(unsigned long long)contained,Gu.started,Gu.quiesced,Gu.fault,Gu.retained,Gu.dma_count,Gu.flrs);
  GuCheckpointReport();
  if(EFI_ERROR(contained) || !GuSafeToReturn() || Gu.allocations || (Gu.started && result))Halt();
  gpu_unlock_610_release_shared(&shared);Gu.armed=FALSE;
  /* Free the 46-84 MB firmware asset cache before GOP reconnect and StartImage
     so <4 GiB conventional memory is not split during Windows winload.efi boot. */
  GuReleaseAssets();
  status=result?EFI_DEVICE_ERROR:EFI_SUCCESS;
finish:
  if(!EFI_ERROR(status) && attempted) {
    GuLogText("HANDOFF_STATE stage=transaction_verified\n");
    if(release_attempted) {
      Stage="post-unlock-handoff";status=RestoreDisplayForWindows(PendingOwner.agent);
    } else if(already_exclusive) {
      Stage="post-unlock-handoff";status=VerifySelectors("POST-FLR");
    }
    if(!EFI_ERROR(status)) {
      if(KOH_INTERNAL_DISK_MODE)GuAttemptFlagClear();
      GuLogText("HANDOFF_STATE stage=handoff_prepared\n");
    }
  }
  if(release_attempted && (EFI_ERROR(status) || Gu.fault))ReleaseHalt(status,attempted);
  if(attempted && !GuSafeToReturn())Halt();
  if(GuLogReady())GuLog("FINAL status=%#llx stage=%s attempted=%u driver_release=%u clean=%u\n",(unsigned long long)status,Stage,attempted,release_attempted,GuSafeToReturn());
  else GuConsole("Preflight or logging failed; no new attempt will start.\n");
  if(!GuLogReady()){status=EFI_DEVICE_ERROR;if(release_attempted)ReleaseHalt(status,attempted);if(Gu.started)Halt();}
  if(attempted && !GuSafeToReturn())Halt();
  if(!attempted && !Gu.started && !release_attempted) {
#if defined(GU_CHAIN_STAGE2) && GU_CHAIN_STAGE2
    if(!Stage2Image)PreloadStage2();
#else
    if(KOH_INTERNAL_DISK_MODE && !GU_CHAINED_STAGE && !WindowsImage)PreloadWindows();
#endif
  }
  EFI_STATUS closed=GuIoClose();
  if(EFI_ERROR(closed)){if(release_attempted)ReleaseHalt(closed,attempted);if(Gu.started)Halt();status=closed;}
  if(Gu.owned) {
    closed=Gu.bs->CloseProtocol(Gu.handle,&PciGuid,Image,NULL);
    if(EFI_ERROR(closed)){if(release_attempted)ReleaseHalt(closed,attempted);if(Gu.started)Halt();status=closed;}else Gu.owned=FALSE;
  }
  GuReleaseAssets();
  if(!EFI_ERROR(status) && attempted) {
    GuConsole("GPU restored after FLR and GOP reconnect; selector outcome logged. Starting Windows.\n");
    UINTN bytes=0;CHAR16 *data=NULL;
#if defined(GU_CHAIN_STAGE2) && GU_CHAIN_STAGE2
    GuConsole("Chaining to next GPU unlock stage.\n");
    /* Unload WindowsImage before Stage2 so two copies of bootmgfw.efi never share <4 GiB RAM. */
    if(WindowsImage){Gu.bs->UnloadImage(WindowsImage);WindowsImage=NULL;}
    GuFree(WindowsDevicePath);WindowsDevicePath=NULL;
    status=Gu.bs->StartImage(Stage2Image,&bytes,&data);
    if(data){GuFree(data);data=NULL;}
    /* Stage2 only returns here if it failed to launch or cleanly skipped without touching hardware
       (any post-attempt failure in Stage2 halts inside Stage2 and never returns).
       Reload WindowsImage once and boot Windows so previously unlocked card(s) remain unlocked. */
    GuScreenDetached=FALSE;
    GuConsole("Next GPU stage exited cleanly without starting Windows; continuing to Windows Boot Manager.\n");
    if(!EFI_ERROR(PreloadWindowsEx(FALSE)) && WindowsImage) {
      bytes=0;
      status=Gu.bs->StartImage(WindowsImage,&bytes,&data);
      if(data){GuFree(data);data=NULL;}
    }
#else
    status=Gu.bs->StartImage(WindowsImage,&bytes,&data);
    if(data){GuFree(data);data=NULL;}
#endif
    /* Returning after a hardware attempt could permit accidental rerun. */
    GuScreenDetached=TRUE;Halt();
  }
  else GuConsole("Attempt cancelled or rejected. Returning without another attempt.\n");
  if(!attempted && !Gu.started && !release_attempted) {
#if defined(GU_CHAIN_STAGE2) && GU_CHAIN_STAGE2
    /* Earlier card in an N-GPU chain skipped cleanly: still chain forward so remaining cards can unlock. */
    if(EFI_ERROR(status) && status!=EFI_ABORTED && status!=EFI_TIMEOUT)PausePreflightFailure();
    if(Stage2Image) {
      if(WindowsImage){Gu.bs->UnloadImage(WindowsImage);WindowsImage=NULL;}
      GuFree(WindowsDevicePath);WindowsDevicePath=NULL;
      GuConsole("Current GPU stage skipped cleanly; chaining to next GPU unlock stage.\n");
      UINTN bytes=0;CHAR16 *data=NULL;
      status=Gu.bs->StartImage(Stage2Image,&bytes,&data);
      if(data){GuFree(data);data=NULL;}
    }
    if(KOH_INTERNAL_DISK_MODE && !GU_CHAINED_STAGE) {
      if(!WindowsImage)PreloadWindowsEx(FALSE);
      if(WindowsImage) {
        GuConsole("Internal-disk mode: booting Windows normally without GPU unlock.\n");
        UINTN bytes=0;CHAR16 *data=NULL;
        Gu.bs->StartImage(WindowsImage,&bytes,&data);
        if(data)GuFree(data);
      }
    }
#else
    if(GU_CHAINED_STAGE) {
      /* Terminal chained stage skipped cleanly without touching hardware: show any preflight error
         briefly and return to the parent stage, which owns the single Windows fallback boot. */
      if(EFI_ERROR(status) && status!=EFI_ABORTED && status!=EFI_TIMEOUT)PausePreflightFailure();
    } else if(KOH_INTERNAL_DISK_MODE && WindowsImage) {
      GuConsole("Internal-disk mode: booting Windows normally without GPU unlock.\n");
      UINTN bytes=0;CHAR16 *data=NULL;
      Gu.bs->StartImage(WindowsImage,&bytes,&data);
      if(data)GuFree(data);
    }
#endif
  }
  if(WindowsImage)Gu.bs->UnloadImage(WindowsImage);
#if defined(GU_CHAIN_STAGE2) && GU_CHAIN_STAGE2
  if(Stage2Image)Gu.bs->UnloadImage(Stage2Image);
  GuFree(Stage2DevicePath);Stage2DevicePath=NULL;
#endif
  GuFree(WindowsDevicePath);WindowsDevicePath=NULL;
  if(EFI_ERROR(status) && status!=EFI_ABORTED && status!=EFI_TIMEOUT && !release_attempted && !GU_CHAINED_STAGE && !GU_CHAIN_STAGE2)PausePreflightFailure();
  return status;
}
