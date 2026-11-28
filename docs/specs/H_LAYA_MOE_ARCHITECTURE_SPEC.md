# H-Laya-MoE — Spécification d'Architecture & Plan d'Implémentation Automatisable (`agy`)

> **Statut :** Spécification gelée v1.0 (cible `ROADMAP.md` Phase 6 / `v0.6.0`)  
> **Ancrage :** [ROADMAP.md](../../ROADMAP.md) · [goals.json](../../.agents/autonomy/goals.json) (`GOAL-HLAYA-MOE-ARCHITECTURE`)  
> **Routage d'intelligence `agy` :** **Gemini 4 Carbon** (architecture, preuves Lean 4, audits épistémiques tri-axiaux) · **Gemini 4 Neon** (implémentation Rust/PyTorch H-Net, OpenLaya, MoE/DiLoCo) · **Gemini 4 Hydrogen** (tests unitaires/property-based, curation, déploiement FinOps)

---

## Résumé Exécutif & Objectifs d'Ingénierie

Ce document spécifie l'architecture de bout en bout **H-Laya-MoE** et son plan d'implémentation automatisable dans Google Antigravity (`agy`). L'objectif est de dépasser la double limite des architectures centralisées d'auto-formalisation et des réseaux Mixture-of-Experts (MoE) communautaires actuels :

1. **Éliminer le goulot d'étranglement WAN et la fragilité des tokenizers BPE** grâce au *Dynamic Chunking (DC)* hiérarchique byte-level à deux étages **`(3,3)-DC`** issu de **H-Net (`arXiv:2507.07955`)**, qui compresse dynamiquement les séquences de code Lean 4, Rust et LaTeX d'un facteur moyen de **7,2×** avant tout routage réseau.
2. **Orchestrer un raisonnement arborescent dans l'espace des chunks latents** en couplant un routeur décisionnel non-autorégressif ultra-rapide de **Système 1 (`OpenLaya`, latence < 35 ms, élagage MCTS et filtrage axiomatique)** avec un méta-planificateur de **Système 2 (`DeepSeek Reasoning`)** qui distribue des sous-tâches découplées vers **quatre pools de MoEs spécialisés** sur HiveMind.
3. **Garantir une rigueur épistémique tri-axiale (« StrongGravity Gate »)** en combinant le découplage Énoncé / Preuve et la double vérification noyau Rust (`nanoda`) éprouvés sur les 13 millions de lignes de `anthropics/fermats-last-theorem` avec un banc de falsification sémantique et physique directement dérivé des failles identifiées dans `openai/NavierStokesAndEuler`.
4. **Respecter des contraintes matérielles et budgétaires strictes :** exécution intégrale des workers sur des GPU grand public **sous 8 Go de VRAM** (plafond certifié **6,88 Go**, synchronisation asynchrone DiLoCo-QLoRA), distillation initiale sur un **seul GPU 16 Go de VRAM**, déploiement serverless scale-to-zero (**`min_replicas = 0`**) et extinction automatique immédiate des instances Spot GPU après benchmark.

---

## 1. Architecture du Monorepo & Configuration Google Antigravity (`agy`)

L'implémentation est structurée en monorepo hybride **Rust / Python / Lean 4** piloté par des règles déterministes Antigravity afin d'interdire toute génération de code factice (stubs) ou dérive d'infrastructure.

### 1.1 Arborescence cible du dépôt

```text
hivemind-hlaya-moe/
├── AGENTS.md                                # Contrat global multi-agents Antigravity & topologie MCP
├── .agent/
│   ├── rules/
│   │   ├── 00-epistemic-zero-stub.md        # Garde-fou AST strict (Python, Rust, Lean 4)
│   │   ├── 01-vram-and-cloud-finops.md      # Plafond 8 Go VRAM worker, min_replicas=0, Spot teardown
│   │   └── 02-triaxial-verification.md      # Obligation des 3 verrous avant validation d'un PR
│   └── workflows/
│       ├── wf1-curate-hivelean.md           # Pipeline Phase 1 : FLT + Audit Navier-Stokes
│       ├── wf2-distill-hnet-adapter.md      # Pipeline Phase 2 : Greffe Mamba-2 + (3,3)-DC
│       ├── wf3-train-diloco-multimoe.md     # Pipeline Phase 3 : Spécialisation 4 MoEs sur HiveMind
│       └── wf4-run-triaxial-benchmark.md    # Pipeline Phase 4 : Benchmark bout-en-bout & télémétrie
├── crates/
│   ├── hlaya-ast-guard/                     # Scanner Rust Tree-sitter anti-stub & extracteur DAG Lean 4
│   ├── hlaya-nanoda-bridge/                 # Wrapper Rust autour du vérificateur nanoda + comparator
│   └── hivemind-chunk-rpc/                  # Transport binaire Protobuf/QUIC des macro-chunks H-Net
├── python/
│   ├── pyproject.toml                       # Géré exclusivement via uv, ruff, pytest, hypothesis, mutmut
│   └── hlaya_moe/
│       ├── hnet/                            # Encodeur/Décodeur Mamba-2, Routing Cosinus, Smoothing EMA, STE
│       ├── distill/                         # Distillation modulaire Annexe F sur Qwen2.5-Coder / DeepSeek
│       ├── orchestrator/                    # Système 1 OpenLaya + Système 2 DeepSeek DAG + MCTS latent
│       ├── moe_pools/                       # 4 pools d'experts QLoRA + boucle DiLoCo INT8
│       └── audit/                           # Rétro-traducteur sémantique & falsificateur physique
└── lean/
    ├── lakefile.toml                        # Lean 4.34+ avec Mathlib épinglé par commit SHA
    ├── HiveLeanInterfaces/                  # Signatures figées sans corps de preuves
    └── HiveLeanProofs/                      # Preuves isolées vérifiées par Lean + nanoda
```

### 1.2 Serveurs MCP (Model Context Protocol) requis dans Antigravity

| Serveur MCP | Binaire / Commande | Rôle dans la boucle autonome `agy` | Garde-fou déterministe |
| :--- | :--- | :--- | :--- |
| `mcp-lean4-repl` | `lake env repl` | Vérification incrémentale des tactiques Lean 4 en mémoire sans recharger Mathlib à chaque essai. | Timeout strict à `15 s` par lemme ; rejet immédiat des tactiques non terminales. |
| `mcp-nanoda-verifier` | `cargo run --release -p hlaya-nanoda-bridge` | Double vérification hors-ligne du binaire `.olean` exporté via le noyau indépendant en Rust `nanoda` et `leanprover/comparator`. | Exécution dans un conteneur sans accès réseau ; empreinte SHA-256 de l'énoncé cible. |
| `mcp-ast-antistub` | `cargo run --release -p hlaya-ast-guard` | Analyse syntaxique statique avant tout commit Python, Rust ou Lean 4. | Bloque `sorry`, `admit`, `axiom`, `native_decide`, `unsafe`, `partial def`, `implemented_by`, `extern`, `pass`, `TODO`, `unimplemented!()`. |
| `mcp-vram-telemetry` | `uv run python -m hlaya_moe.telemetry` | Profilage mémoire CUDA/Metal et journalisation cryptographique SHA-256 des métriques d'entraînement/inférence. | Échec immédiat du test si `max_memory_allocated > 7.5 GiB` en profil Worker citoyen. |

---

## 2. Phase 1 — Pipeline de Données `HiveLean-2026` (FLT Anthropic & Navier-Stokes OpenAI)

Le jeu de données d'entraînement et d'audit **`HiveLean-2026`** combine la scalabilité structurelle du corpus Fermat d'Anthropic et la rigueur critique issue de l'audit du corpus Navier-Stokes d'OpenAI.

### 2.1 Extraction modulaire depuis `anthropics/fermats-last-theorem`

Le dépôt FLT (>13 millions de lignes, 60 475 modules, 29 511 théorèmes) démontre qu'un réseau d'agents ne peut passer à l'échelle que si les **énoncés (interfaces)** sont physiquement découplés des **preuves**. Sa verbosité brute (~5× celle de Mathlib) est élaguée avant injection dans les experts MoE.

**Spécification de l'extracteur Rust `hlaya-ast-guard curateur-flt` :**
- **Séparation Interface / Corps :** pour chaque théorème ou lemme du graphe `prove2me`, extraire un tuple `(InterfaceHeader, DependencySignatures, NaturalLanguageIntent, TacticBody)`.
- **Compression syntaxique des preuves :** élaguer par réécriture AST les séquences tactiques dégénérées (chaînes `rw` redondantes, `have` inutilisés dans le terme final détectés via l'arbre d'élaboration Lean) afin de ne conserver que des preuves denses pour le `MoE-Pool-B`.
- **Empaquetage auto-contenu ≤ 8K octets :** chaque unité d'entraînement contient exactement les signatures typées de ses dépendances directes de rang 1, garantissant qu'un worker HiveMind de 8 Go de VRAM peut compiler et prouver la feuille sans charger l'arbre global des 60 475 fichiers.

### 2.2 Construction du Banc de Falsification depuis `openai/NavierStokesAndEuler`

Le dépôt `NavierStokesAndEuler` fournit : (a) un corpus positif d'analyse fonctionnelle des EDP (espaces de Sobolev, opérateurs de Riesz, estimations d'énergie et de vorticité), et (b) un **benchmark contrastif négatif obligatoire (`NS-Epistemic-Trap-Suite`)** :

| Classe de pathologie | Mécanisme observé dans `NavierStokesAndEuler` | Transformation en paire contrastive pour `HiveLean-2026` | Expert MoE cible |
| :--- | :--- | :--- | :--- |
| **Type I — Dérive Sémantique (« Lost in Translation »)** | Le code Lean compile sans `sorry`, mais renforce silencieusement les hypothèses du manuscrit mathématique (ex. régularité portée de $m+4$ à $m+5$ dérivées, exposants de Hölder modifiés, ou injection d'une structure externe `PhysicalFields` postulée au lieu d'être construite). | Paires étiquetées `[REJECT_SEMANTIC_DRIFT]` associant l'énoncé LaTeX original et la signature Lean altérée, avec annotation exacte de la précondition surnuméraire. | `MoE-Pool-C` (Rétro-Traducteur Sémantique) |
| **Type II — Vacuité Physique & Non-Constructibilité** | Forçage défini tautologiquement a posteriori comme le résidu algébrique de l'EDP (`f := ∂_t u + (u·∇)u + ∇p - νΔu`), ou utilisation de filtres asymptotiques non constructifs `Filter.atTop` repoussant le domaine de validité à une échelle spatiale sub-nanométrique (< 0,7 nm, rupture du milieu continu) ou à des constantes $> 10^{25}$. | Paires étiquetées `[REJECT_PHYSICAL_VACUITY]` entraînant l'extracteur d'invariants dimensionnels et d'échelles effectives à lever une alerte bloquante malgré le succès du typage Lean. | `MoE-Pool-D` (Falsificateur Physique & Numérique) |

### 2.3 Format canonique d'enregistrement (`HiveLeanRecord`)

Chaque entrée du dataset Parquet `hivelean_2026_v1.parquet` respecte le schéma strict suivant :
- `record_id` (UUIDv7) & `sha256_digest` (intégrité cryptographique de l'énoncé) ;
- `source_corpus` (`FLT_ANTHROPIC` | `MATHLIB4` | `PHYSLIB` | `NS_OPENAI_POSITIVE` | `NS_OPENAI_TRAP`) ;
- `raw_utf8_bytes` (flux brut UTF-8 destiné à l'encodeur H-Net sans pré-tokenisation) ;
- `interface_stub_lean` (signature formelle immuable à certifier par `leanprover/comparator`) ;
- `target_proof_or_verdict` (corps de preuve Lean 4 valide OU étiquette structurée de rejet épistémique) ;
- `physical_bounds_json` (contraintes dimensionnelles, bornes d'échelle spatiale/temporelle et régularité maximale autorisée).

---

## 3. Phase 2 — Architecture Mathématique & PyTorch du Module H-Net `(3,3)-DC`

Conformément à [H-Net (`arXiv:2507.07955`)](https://arxiv.org/abs/2507.07955), nous adoptons une hiérarchie **H-Net à 2 étages (`S = 2`)** opérant directement sur les octets UTF-8 pour éliminer la dégradation BPE sur les symboles Unicode mathématiques et l'indentation syntaxique.

### 3.1 Dimensionnement des étages hiérarchiques

| Étage `s` | Composant | Architecture des couches | Dimension `D^s` | Longueur moyenne `L^s` | Rôle fonctionnel |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **Entrée** | Octets UTF-8 | Table d'embedding 256 octets | `D^0 = 1024` | `L^0 = 8192` | Ingestion universelle sans tokenizer (Lean 4, Rust, Python, LaTeX). |
| **Étage 0** | `E^0` / `D^0` (Local Edge) | 4 couches **Mamba-2** (sans MLP, $\approx 6 \cdot (D^0)^2$ param./couche) | `D^0 = 1024` | `8192` | Compression locale à coût linéaire $O(L^0)$, absorption espaces/Unicode, zéro KV-cache. |
| **Chunking 0** | `DC^0` (`N^0 = 3`) | Routeur Cosinus + Downsampler / Smoothing EMA + STE | `1024 → 1536` | `L^1 ≈ 2900` | Segmentation morphologique et lexicale adaptative. |
| **Étage 1** | `E^1` / `D^1` (Local Edge) | Hybride `T1M4` (Encodeur) / `M4T1` (Décodeur) avec `SWA = 1024` | `D^1 = 1536` | `L^1 ≈ 2900` | Stabilisation des frontières tactiques (1 couche Attention locale + 4 couches Mamba-2). |
| **Chunking 1** | `DC^1` (`N^1 = 3`) | Routeur Cosinus + Downsampler / Smoothing EMA + STE | `1536 → D_main` | `L^2 ≈ 1130` | Extraction des **Macro-Chunks** (tactique complète, signature de lemme, clause logique). |
| **Étage 2** | Backbone `M` (HiveMind) | Fédération Multi-MoE (base `Qwen2.5-Coder-7B` ou `DeepSeek-R1-Distill-7B`) | `D^2 = 3584` | `L^2 ≈ 1130` | Raisonnement profond et synthèse distribuée sur séquences **7,2×** plus courtes. |

*Note changement de dimension (`D^s → D^{s+1}`) :* concaténation d'un vecteur d'état entraînable partagé de taille `D^{s+1} - D^s` à la montée, troncature aux `D^s` premières coordonnées à la descente (avec adaptateur MLP léger uniquement à l'interface d'un backbone gelé en distillation).

### 3.2 Équations exactes du Dynamic Chunking (`DynamicChunkingStage`)

Opérations strictement causales en `bfloat16` avec norme cosinus en `float32` :

1. **Routage par Similarité Cosinus Causale :**
   - `q_t = W_q(x_hat_t)`, `k_t = W_k(x_hat_t)`
   - `p_1 = 1.0`
   - Pour $t \ge 2$ : $p_t = 0.5 \cdot \left(1.0 - \frac{\langle q_t, k_{t-1} \rangle}{\max(\|q_t\|_2 \|k_{t-1}\|_2, 10^{-8})}\right) \in [0, 1]$
   - Indicateur binaire de frontière : $b_t = \mathbb{1}[p_t \ge 0.5]$
2. **Downsampler (Sélection Directe sans Pooling) :**
   - Indices $\{t_1, \dots, t_K\}$ tels que $b_{t_k} = 1$ ; $x^{s+1}_k = \text{PadExpand}(\hat{x}^s_{t_k})$, $P_k = p_{t_k}$.
3. **Smoothing Module (EMA Causale dans le Dechunker) :**
   - $\bar{z}_1 = \hat{z}_1$ ; pour $k \ge 2$ : $\bar{z}_k = P_k \hat{z}_k + (1 - P_k) \bar{z}_{k-1}$.
4. **Upsampler Causal & Straight-Through Estimator (STE) :**
   - $c_t = p_t$ si $b_t = 1$, sinon $1 - p_t$
   - $c^{\text{ste}}_t = c_t + (1 - c_t).\text{detach}()$
   - $\text{idx}_t = \text{cumsum}(b)_t$ ; $\text{dechunk}_t = c^{\text{ste}}_t \cdot \bar{z}_{\text{idx}_t}$.
5. **Norm Balance & Connexion Résiduelle Projetée :**
   - `RMSNorm` obligatoire en sortie de chaque sous-réseau (`E^s`, `M`, `D^s`).
   - Projection `W_res` initialisée proche de zéro (`std = 1e-3`) uniquement sur la branche résiduelle :
     $z^s_t = \text{Dechunk}(\hat{z}^{s+1}, p^s)_t + W_{\text{res}}(\text{RMSNorm}(\hat{x}^s_t))$.
6. **Ratio Loss & Learning Rates (`muP`) :**
   - $F = \text{mean}(b_t)$ (sans gradient), $G = \text{mean}(p_t)$ :
     $\mathcal{L}_{\text{ratio}}^s = \frac{N^s}{N^s - 1} \left((N^s - 1) F G + (1 - F)(1 - G)\right)$
   - $\mathcal{L}_{\text{total}} = \mathcal{L}_{\text{AR}} + \alpha (\mathcal{L}_{\text{ratio}}^0 + \mathcal{L}_{\text{ratio}}^1)$ avec $\alpha = 0.03$.
   - `lr_stage_0 = 2.0 * lr_base`, `lr_stage_1 = 1.5 * lr_base`, `lr_main = 1.0 * lr_base`.

### 3.3 Protocole de Distillation Modulaire Rapide (1 GPU 16 Go VRAM — Annexe F H-Net)

- **Backbone gelé :** `Qwen2.5-Coder-7B-Instruct` ou `DeepSeek-R1-Distill-Qwen-7B` en `NF4` (~3,8 Go VRAM).
- **Étape 2A (Warmup d'alignement — 20B octets `HiveLean-2026`) :** supervision auxiliaire `L_BCE` sur les débuts de tokens + `0.02 * L_MSE` d'alignement d'états cachés décalée d'une position causale (contournant le *tokenization bias*).
- **Étape 2B (Libération end-to-end — 30B octets) :** décroissance progressive de `L_BCE` vers `L_AR + 0.03 * (L_ratio^0 + L_ratio^1)` pour découvrir les macro-chunks optimaux Lean 4 / Rust / LaTeX.

---

## 4. Phase 3 — Orchestration OpenLaya + DeepSeek Reasoning + Fédération Multi-MoE sur HiveMind

### 4.1 Couplage Système 1 (`OpenLaya`) / Système 2 (`DeepSeek Reasoning`) dans l'espace latent

L'arbre de recherche opère exclusivement au niveau **Étage 2 (`z_hat^2`, Macro-Chunks)** :
1. **Filtrage et Routage Système 1 (`OpenLaya`, < 35 ms local) :** inspecte en $O(1)$ le vecteur latent $x^2_k$ et l'incertitude du routeur $p_t^{(1)}$ :
   - **Mode Laminaire (Système 1) :** $p_t^{(1)} > 0.85$ et complexité logique basse → $N_{\text{eff}} \approx 7\text{–}9$, routage vers un unique expert MoE.
   - **Mode Bifurcation « Deep Think » (Système 2) :** $0.50 \le p_t^{(1)} \le 0.68$ sur nœud non trivial → abaissement local $N^1 : 3 \to 2$ et expansion **MCTS latente** ($K = 3\text{–}4$ branches parallèles).
2. **Décomposition DAG (`DeepSeek Reasoning`) :** consomme les macro-chunks compressés et produit un **DAG JSON typé** de sous-objectifs dont chaque nœud porte une signature Lean 4 figée (`InterfaceStub`).

### 4.2 Les 4 Pools MoE Fédérés & Budget VRAM Certifié (≤ 8 Go Worker)

**Budget mémoire certifié sur GPU grand public 8 Go (RTX 2070 / 3060 / 4060 8 Go) :**
- Backbone 7B partagé `NF4` (double quant) : **3,75 Go**
- Étages locaux H-Net (`E^0, E^1, D^1, D^0`, ~280M param. `bf16/fp16`) : **0,58 Go**
- Routeur Système 1 OpenLaya + cache de 4 adaptateurs QLoRA (`r=32, alpha=64`) : **0,45 Go**
- États récurrents Mamba-2 + KV-cache réduit 7,2× à l'étage 2 (`L^2 ≤ 1536`) : **1,15 Go**
- Buffers RPC `hivemind-chunk-rpc` + contexte CUDA : **0,95 Go**
- **Total maximal alloué : 6,88 Go VRAM** (marge de sécurité **1,12 Go**, zéro OOM ; garde `mcp-vram-telemetry` bloquante au-delà de **7,5 GiB**).

| Pool MoE HiveMind | Données de spécialisation QLoRA | Entrée reçue (Macro-Chunks) | Sortie produite |
| :--- | :--- | :--- | :--- |
| **`MoE-Pool-A` (Architecte Formel)** | Graphes `prove2me` de FLT + `Mathlib4` & `PhysLib` | Spécification + signatures amont | Squelette DAG de lemmes intermédiaires avec signatures Lean 4 complètes sans `sorry` dans les types. |
| **`MoE-Pool-B` (Tacticien & Solveur)** | Preuves denses FLT (29 511 thm) + EDP positives + Rust vérifié | `InterfaceStub` + contexte ≤ 1130 chunks | Corps de preuve tactique `by ...` ou implémentation Rust sans stub. |
| **`MoE-Pool-C` (Rétro-Traducteur Sémantique)** | Paires bidirectionnelles `(Lean 4 ↔ LaTeX/NL)` + pièges Type I `NavierStokesAndEuler` | Code Lean compilé masqué du prompt initial | Énoncé rétro-traduit + rapport de conformité des hypothèses (`m+4 → m+5`). |
| **`MoE-Pool-D` (Falsificateur Physique & Numérique)** | Corpus `PhysLib` + pièges Type II `NavierStokesAndEuler` (forçages résiduels, `Filter.atTop`) | AST Lean élaboré + constantes et termes sources | Certificat d'admissibilité dimensionnelle, bornes constructives explicites et test de non-vacuité. |

### 4.3 Transport `HiveChunkPacket` & Entraînement Collaboratif `DiLoCo-QLoRA`

- **Transport WAN :** seuls les macro-chunks sélectionnés ($b_t^{(0)}=1 \land b_t^{(1)}=1$) circulent en Protobuf/QUIC quantifiés `FP8 (E4M3)` + vecteur `P_k` (`FP16`) → **−86 %** de trafic WAN vs token-par-token sur un fichier de 8 192 octets.
- **Boucle DiLoCo :** boucle interne locale $H = 500$ pas (adaptateurs QLoRA + routeur DC) ; boucle externe en pseudo-gradients `INT8` + momentum Nesterov ($\mu = 0.9$, $\text{lr}_{\text{outer}} = 0.7$), signés SHA-256 et crédités en unités vérifiables compatibles BOINC.

---

## 5. Phase 4 — Protocole de Vérification Tri-axiale (« StrongGravity Gate »)

Aucune branche n'est fusionnée dans le *Smoothing Module* final sans passer les **3 portes déterministes** :

1. **Porte 1 — Intégrité Syntaxique & Double Noyau Indépendant (Anti-Triche) :**
   - `hlaya-ast-guard` (< 5 ms) bloque `sorry`, `admit`, `axiom`, `unsafe`, `partial`, `native_decide`, `implemented_by`, `extern` et toute redéfinition des types de l'énoncé.
   - Lean 4.34+ + `leanprover/comparator` (égalité bit-à-bit avec `InterfaceStub` ; `#print axioms ⊆ {propext, Quot.sound, Classical.choice}`).
   - Contre-vérification hors-ligne du `.olean` par le noyau indépendant Rust **`nanoda`**.
2. **Porte 2 — Fidélité Sémantique Bidirectionnelle (Anti-« Lost in Translation ») :**
   - Rétro-traduction aveugle par `MoE-Pool-C` → comparaison `H_source` vs `H_lean` ; tout renforcement silencieux d'hypothèse renvoie un contre-exemple au planificateur DeepSeek.
3. **Porte 3 — Admissibilité Physique & Constructibilité Effective (Anti-Vacuité) :**
   - `MoE-Pool-D` interdit les forçages résiduels tautologiques (`f := PDE(u)`) et exige/estime la borne constructive `X_0` de tout filtre asymptotique `Filter.atTop`, reclassant tout régime sub-nanométrique (< 0,7 nm) ou constantes $> 10^{25}$ hors régime physique.

---

## 6. Plan d'Exécution Séquentiel pour Antigravity (`agy`) & Critères d'Acceptation (KPIs)

| Sprint | Objectif | Commandes de Validation | Critères d'Acceptation (KPIs) |
| :---: | :--- | :--- | :--- |
| **Sprint 1** | Fondations Rust (`hlaya-ast-guard`, `hlaya-nanoda-bridge`, `hivemind-chunk-rpc`), projet `uv`, extracteur FLT + `NS-Epistemic-Trap-Suite` | `cargo test --workspace` · `uv run ruff check .` · `uv run pytest tests/test_curation.py` | 100 % des pièges `sorry`/`native_decide`/axiomes bloqués en `< 5 ms` ; `10 000` paires FLT découplées + `200` pièges Navier-Stokes avec manifeste SHA-256. |
| **Sprint 2** | PyTorch H-Net `(3,3)-DC` (`CosineBoundaryRouter`, `CausalEMASmoother`, `STEUpsampler`, `RatioLoss`, Mamba-2) + causalité Jacobienne + distillation Annexe F 16 Go VRAM | `uv run pytest tests/test_hnet_causality.py` · `uv run mutmut run --paths-to-mutate python/hlaya_moe/hnet/` | 0 fuite causale sur `500` séquences aléatoires (`Hypothesis`) ; compression stabilisée `6,5–8,0` octets/chunk sur Lean 4 ; pic entraînement `≤ 15,2 Go` VRAM. |
| **Sprint 3** | `Boundary-Triggered MCTS` OpenLaya + DeepSeek DAG + 4 pools QLoRA 8 Go VRAM + `HiveChunkPacket` + DiLoCo INT8 | `uv run pytest tests/test_worker_vram_ceiling.py` · `cargo test -p hivemind-chunk-rpc` | Pic worker `≤ 7,2 Go` VRAM à `L^0 = 8192` ; latence Système 1 OpenLaya `< 35 ms` ; réduction WAN `≥ 80 %` vs token-level. |
| **Sprint 4** | Intégration « StrongGravity Gate » (`mcp-lean4-repl` + `nanoda` + `comparator` + `MoE-Pool-C/D`) + benchmark FLT & Navier-Stokes + Cloud Run `min_replicas=0` | `.agent/workflows/wf4-run-triaxial-benchmark.md` | **100 %** soundness Lean 4.34+ & `nanoda` (`0 sorry`, 0 axiome non standard) ; **≥ 95 %** rappel dérive d'hypothèses ; **100 %** détection vacuité physique ; **0** GPU Spot orpheline & coût repos nul (`min_replicas = 0`). |
