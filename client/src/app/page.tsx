"use client";

import dynamic from "next/dynamic";

const ISSInteriorScene = dynamic(() => import("@/components/ISSInteriorScene"), { ssr: false });
const InteriorCaption = dynamic(() => import("@/components/InteriorCaption"), { ssr: false });
const HalAlertHud = dynamic(() => import("@/components/HalAlertHud"), { ssr: false });
const EmergencyFlash = dynamic(() => import("@/components/EmergencyFlash"), { ssr: false });
const ProcedureProgressHud = dynamic(() => import("@/components/ProcedureProgressHud"), { ssr: false });

export default function Home() {
  return (
    <div className="h-screen w-screen relative">
      <ISSInteriorScene />
      <InteriorCaption />
      <HalAlertHud />
      <EmergencyFlash />
      <ProcedureProgressHud />
    </div>
  );
}
