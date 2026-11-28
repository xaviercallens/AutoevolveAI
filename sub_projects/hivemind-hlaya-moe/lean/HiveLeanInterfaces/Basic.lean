/-
  HiveLeanInterfaces.Basic
  Frozen interface types and formal Prop specifications for H-Laya-MoE.
  Proof bodies are strictly forbidden in this module and live exclusively
  under `HiveLeanProofs/`.
-/

namespace HiveLeanInterfaces

/-- Worker VRAM budget breakdown in megabytes matching Spec Section 4.2. -/
structure WorkerVramBudget where
  backboneNf4Mb : Nat
  hnetLocalMb : Nat
  openLayaQloraMb : Nat
  mambaKvCacheMb : Nat
  rpcCudaCtxMb : Nat
  hardGateMb : Nat
  gpuCapacityMb : Nat
  deriving Repr, DecidableEq

/-- Sum of all active VRAM allocations on a citizen 8 GB GPU worker. -/
def WorkerVramBudget.totalAllocatedMb (b : WorkerVramBudget) : Nat :=
  b.backboneNf4Mb + b.hnetLocalMb + b.openLayaQloraMb + b.mambaKvCacheMb + b.rpcCudaCtxMb

/-- Certified worker memory profile from Spec Section 4.2 (total 6880 MB <= 7500 MB < 8192 MB). -/
def certifiedWorkerBudget : WorkerVramBudget :=
  { backboneNf4Mb := 3750
    hnetLocalMb := 580
    openLayaQloraMb := 450
    mambaKvCacheMb := 1150
    rpcCudaCtxMb := 950
    hardGateMb := 7500
    gpuCapacityMb := 8192 }

/-- Byte accounting for a self-contained decoupled FLT leaf package (Spec Section 2.1). -/
structure ChunkPackageMetrics where
  depSigBytes : Nat
  headerBytes : Nat
  proofBytes : Nat
  maxPackageBytes : Nat
  deriving Repr, DecidableEq

/-- Total UTF-8 payload size of a decoupled rank-1 FLT training unit. -/
def ChunkPackageMetrics.totalBytes (m : ChunkPackageMetrics) : Nat :=
  m.depSigBytes + m.headerBytes + m.proofBytes

/-- Physical spatial scale descriptor in tenths of nanometers (7 = 0.7 nm continuum limit). -/
structure PhysicalScaleGate where
  effectiveScaleTenthsNm : Nat
  continuumMinTenthsNm : Nat
  deriving Repr, DecidableEq

/-- Continuum Navier-Stokes validity predicate (effective scale >= 0.7 nm). -/
def PhysicalScaleGate.isContinuumAdmissible (g : PhysicalScaleGate) : Prop :=
  g.continuumMinTenthsNm ≤ g.effectiveScaleTenthsNm

/-- Decoupled FLT algebraic state descriptor for modular rank-1 leaf invariants. -/
structure FltLeafBound where
  level : Nat
  weight : Nat
  conductor : Nat
  primeP : Nat
  deriving Repr, DecidableEq

/-- Additive arithmetic complexity weight for a modular FLT leaf state. -/
def FltLeafBound.energy (s : FltLeafBound) : Nat :=
  s.level + s.weight + s.conductor + s.primeP

/-- Frozen Spec 1: Certified worker VRAM sum equals 6880 MB and stays below 7500 MB and 8192 MB. -/
def CertifiedVramCeilingSpec : Prop :=
  certifiedWorkerBudget.totalAllocatedMb = 6880 ∧
    certifiedWorkerBudget.totalAllocatedMb ≤ certifiedWorkerBudget.hardGateMb ∧
    certifiedWorkerBudget.hardGateMb < certifiedWorkerBudget.gpuCapacityMb

/-- Frozen Spec 2: Self-contained FLT package total size respects the 8192-byte ceiling. -/
def SelfContainedPackageLimitSpec
    (m : ChunkPackageMetrics)
    (_h : m.depSigBytes + m.headerBytes + m.proofBytes ≤ 8192) : Prop :=
  m.totalBytes ≤ 8192

/-- Frozen Spec 3: Type I semantic drift (`m + 4 -> m + 5`) is a strict order strengthening. -/
def SemanticRegularityDriftSpec (m : Nat) : Prop :=
  m + 4 < m + 5

/-- Frozen Spec 4: Type II sub-nanometer regime (< 0.7 nm, i.e. < 7 tenths nm) is inadmissible. -/
def SubNanometerContinuumVacuitySpec
    (scaleTenthsNm : Nat)
    (_h : scaleTenthsNm < 7) : Prop :=
  ¬ (PhysicalScaleGate.mk scaleTenthsNm 7).isContinuumAdmissible

/-- Frozen Spec 5: Right additive identity for decoupled FLT leaf energy. -/
def FltEnergyAddZeroSpec (s : FltLeafBound) : Prop :=
  s.energy + 0 = s.energy

/-- Frozen Spec 6: Componentwise monotonicity of decoupled FLT leaf energy. -/
def FltEnergyMonotoneSpec (s₁ s₂ : FltLeafBound) : Prop :=
  s₁.level ≤ s₂.level →
    s₁.weight ≤ s₂.weight →
    s₁.conductor ≤ s₂.conductor →
    s₁.primeP ≤ s₂.primeP →
    s₁.energy ≤ s₂.energy

/-- Frozen Spec 7: Algebraic distributivity underlying discrete Dynamic Chunking ratio bounds. -/
def DynamicChunkRatioIdentitySpec (n f g : Nat) : Prop :=
  n * (f + g) = n * f + n * g

end HiveLeanInterfaces
