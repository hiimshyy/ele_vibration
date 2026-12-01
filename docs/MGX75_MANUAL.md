> [!WARNING]
> **Tài liệu tham chiếu lịch sử:** Ngày `2026-11-27`, qua ảnh nhãn máy thực tế đã xác nhận cả 2 cabin (`car 1`, `car 2`) sử dụng máy kéo gearless **FUJI ML ELEVATOR SDN.BHD — `FJ01-B`** (`15.9 kW`, `380 V`, `In = 37 A`, `30 cực`, puly `Ø400 mm`, treo `2:1`, `191 rpm` @ `2.0 m/s`, khối lượng `390 kg`), **không phải Montanari MGX75**. File này chỉ giữ lại để tham chiếu lịch sử phân tích ban đầu; mọi thông số kỹ thuật chuẩn hiện tại xem tại [`config/sensors.json`](../config/sensors.json) và [`docs/pdm-roadmap.md`](pdm-roadmap.md).

# INSTALLATION, USE AND MAINTENANCE MANUAL

## MGX75 Gearless Traction Machine

**REV 10 — 03/2026**
**Manufacturer:** Montanari Group — Montanari Giulio & C. Srl
**Address:** Via Bulgaria 39 — 41122 Modena — Italy
**Tel:** +39 059 453611 — **Fax:** +39 059 315890
**Website:** [www.montanarigiulio.com](https://www.montanarigiulio.com) — **Email:** info@montanarigiulio.com

---

## 📱 Montanari App

Download the Montanari App — available on Google Play, App Store, and desktop — to access all documentation, configure inverters, download certificates, and more.

---

## 📋 Revision History

Table

| REV. | DATE | DESCRIPTION | EDITED BY | VERIFIED BY | APPROVED BY |
| --- | --- | --- | --- | --- | --- |
| 1 | 11/03/2020 | First Redaction | Marketing Dept | Technical Dept — Alberto Mantovani | STEFANO BERTONI (DTE) |
| 2 | 02/03/2021 | Update | Marketing Dept | Technical Dept — Alberto Mantovani | STEFANO BERTONI (DTE) |
| 3 | 01/10/2021 | Update | Marketing Dept | Technical Dept — Alberto Mantovani | STEFANO BERTONI (DTE) |
| 4 | 11/07/2022 | Update | Marketing Dept | Technical Dept — Alberto Mantovani | STEFANO BERTONI (DTE) |
| 5 | 05/09/2022 | Update | Marketing Dept | Technical Dept — Alberto Mantovani | STEFANO BERTONI (DTE) |
| 6 | 10/03/2023 | Update | Marketing Dept | Technical Dept — Alberto Mantovani | STEFANO BERTONI (DTE) |
| 7 | 09/02/2024 | Update | Marketing Dept | Technical Dept — Alberto Mantovani | FABIO FORNI (DTE) |
| 8 | 03/04/2024 | Update | Marketing Dept | Technical Dept — Alberto Mantovani | ALBERTO MANTOVANI |
| 9 | 05/11/2025 | Update | Marketing Dept | Technical Dept | ALBERTO MANTOVANI (DTE) |
| 10 | 05/03/2026 | Update | Marketing Dept | Technical Dept | ALBERTO MANTOVANI (DTE) |

---

## ⚠️ Warning Symbols

Table

| Symbol | Meaning |
| --- | --- |
| ⚡ | Risk of electric shock — safety measures required |
| ⚠️ | Personal injury hazard — safety measures required |
| 🛡️ | Component damage hazard — precautions required |
| 🔥 | Hot surface — risk of burns |
| 💡 | Tip — useful information before and during installation |
| 📖 | Reference to specific sections of the manual |
| ♻️ | Proper product disposal |

---

## 📑 Table of Contents

1. [GENERAL INFORMATION](#1-general-information)
2. [SAFETY](#2-safety)
3. [IDENTIFICATION AND DATA](#3-identification-and-data)
4. [TRANSPORT AND STORAGE](#4-transport-and-storage)
5. [DESCRIPTION](#5-description)
6. [INSTALLATION](#6-installation)
7. [BRAKE CONNECTION — RESCUE SYSTEM](#7-connection-of-the-brake-for-rescue-system)
8. [OPERATION](#8-operation)
9. [TROUBLESHOOTING, MAINTENANCE AND REPAIR](#9-troubleshooting-maintenance-and-repair)
10. [SPARE PARTS](#10-spare-parts)

---

## 1. GENERAL INFORMATION

### 1.1 Introduction

- These operating instructions must always be available for consultation.
- All persons involved in installation, operation, maintenance, and repair must read and understand these instructions.
- No liability is accepted for malfunctions caused by non-conforming installation or failure to follow instructions.
- Montanari reserves the right to modify units and accessories for technical improvements without prior notice.

### 1.2 Copyright

All rights to these operating instructions belong to **Montanari Giulio & C. S.r.l.** Reproduction or unauthorized distribution is prohibited.

---

## 2. SAFETY

### 2.1 Intended Use

- The MGX75 gearless machine is designed for lift traction applications.
- Modifications affecting safety or tampering with safety devices are strictly prohibited.
- Must be used only under the conditions specified in the supply contract (speed, capacity, roping, etc.).

### 2.2 User's Obligations

- Only authorized, trained, and qualified personnel may install, operate, maintain, and repair the unit.
- Observe all environmental and safety regulations.
- **Do NOT:** clean with high-pressure equipment, weld on the unit, or use it as a grounding point for welding.
- Perform all work only when the unit is not in operation — place a warning sign on the main switch.
- If overheating, unusual noise, or other abnormalities occur — **switch off immediately.**
- Rotating components must be fitted with guards.
- Keep identification plates clean and legible — replace missing plates.

### 2.3 Correct Disposal

Dispose of the product in accordance with local environmental regulations.

### 2.4 Specific Hazards

- **🔥 Hot surfaces** — Danger of burning! The unit surface can become very hot during operation.
- ⚡ When rotating (manually or mechanically), the machine acts as a generator and can produce high voltage.
- ⚡ High voltage is present during configuration — proper precautions required.

### 2.5 Legal References

Table

| # | Standard | Description |
| --- | --- | --- |
| 1 | UNI 10147 | Maintenance — Terminology |
| 2 | EN 81-20 | Safety rules for construction and installation of lifts |
| 3 | EN 81-50 | Safety rules — Examinations and tests |
| 4 | EN 81-21 | Safety rules — New lifts in existing buildings |

---

## 3. IDENTIFICATION AND DATA

### 3.1 Technical Characteristics — MGX75 Series

Table

| Model | Pn (kW) | Speed (RPM) | Vn (V) | Cn (Nm) | In (A) | Cmax (Nm) | Imax (A) | EMF (V·s/rad) | Poles | F (Hz) | Rs (Ω) | Ls (mH) | Static Load (kg) | Inertia (kg·m²) | Duty Cycle | Weight (kg) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| MGX75071203760B | 4.1 | 120 | 380 | 325 | 10 | 590 | 21 | 18 | 24 | 24 | 2 | 41 | 1600 | 1.3 | 240S/H 40% | 190 |
| MGX75071803760B | 6.1 | 180 | 380 | 325 | 14.5 | 590 | 28 | 14 | 24 | 36 | 1 | 22 | 1600 | 1.3 | 240S/H 40% | 190 |
| MGX75072393760B | 8.1 | 239 | 380 | 325 | 19.5 | 590 | 38 | 10 | 24 | 47.8 | 0.6 | 12 | 1600 | 1.3 | 240S/H 40% | 190 |

### Brake Characteristics

Table

| Brake Model | Power | Voltage | Current | Braking Force | Certificate |
| --- | --- | --- | --- | --- | --- |
| EMFO0 | 2 × 162 W | 104 V DC | 2 × 0.8 A | 2 × 325 Nm | EDPS 025 |

### 3.2 Dimensions — Traction Sheave

Table

| Diameter (mm) | Flange (mm) | Rope Diameter (mm) | Groove Pitch (mm) |
| --- | --- | --- | --- |
| 320 | 72 | 8 | 17 |

---

## 4. TRANSPORT AND STORAGE

### 4.1 Handling

- Machines are packed in crates/cages on wooden pallets. **Do NOT stack.**
- Use only the provided eyebolts for lifting — ensure adequate lifting capacity.
- Avoid impacts to the brake disc, levers, and electrical connections.
- Inspect upon receipt — do not install if damaged without manufacturer approval.

**Packaging Symbols:** Keep dry • Handle with care • Attachment point • Upper side • Do not use hooks • Keep away from heat • Fragile • Center of gravity

### 4.2 Storage

- Store in the upright position on a vibration-free wooden base, in a covered, dry location.
- If stored outdoors — cover completely to prevent moisture ingress.
- Check motor and brake operation after installation.
- Repairs must be performed only by the manufacturer or authorized personnel.
- Machine must be connected to an inverter.

---

## 5. DESCRIPTION

### 5.1 General Description

The MGX75 series are **permanent magnet synchronous motors** with a **double brake system**, designed for gearless lift traction applications.

### 5.2 Main Components

- **PTC thermal probe** built into windings — protects against overheating (trip at 130°C).
- **Thermo-contact** — activates cooling fans.
- **Bearings** — permanently lubricated throughout service life; no additional lubrication required.
- No oil or grease required.

### 5.3 Brake Operation

Table

| Condition | Status | Description |
| --- | --- | --- |
| **Not Powered** | Brake Closed | Springs clamp the brake drum — machine is locked |
| **Powered** | Brake Open | Electromagnet releases the drum — machine can rotate |

> 
> ✅ Brake is **factory pre-calibrated** — no user adjustment required.

---

## 6. INSTALLATION

### 6.1 General Requirements

- Install in a building/enclosed travel compartment — **NOT for explosive atmospheres.**
- Ambient temperature: **0°C to +40°C**
- Installation by **qualified personnel only.**
- No welding on the unit — do not use as electrical ground.
- Ensure unobstructed cooling airflow.

### 6.2 Installation Surface

- Must be flat, rigid, and level.
- Levelling tolerance: **0.2 mm**
- Must support full static load (1,600 kg — see Table 2).

### 6.3 Installation Procedure

1. Lift using the eyebolts provided — avoid impacts to sensitive components.
2. Position on foundation and secure.
3. Use bolts — **minimum strength class 8.8.**
4. Tighten to specified torque — do not force fixings.
5. Install safety guards.

### 6.4 Electrical Connections

- **Power cable:** shielded — ground the shield; route separately from other cables.
- **Encoder cable:** keep away from power cable to prevent interference.
- **Brake cables:** one for power, one for microswitch monitoring.

**Brake Microswitch Status:**

Table

| Brake Condition | COM Connection |
| --- | --- |
| Brake Closed | Disconnected |
| Brake Open | Connected |

**Brake Coil Control — Parallel Connection:**

- **Normal operation:** Control Contactor 1 only; keep 2 & 3 closed. Protects against overvoltage and noise.
- **Emergency/Inspection mode:** Use all three contactors. Using only Contactor 1 may cause delayed brake closure.

---

## 7. CONNECTION OF THE BRAKE FOR RESCUE SYSTEM

### 7.1 Release Cable — Machine Room

1. Secure release lever to wall.
2. Connect cable between lever and brake — adjust tension and secure.

### 7.2 Machine-Roomless Installation

- Connect cables between both brake levers and remote release points.
- Secure with rope clamps — ensure equal tension on both sides.

### 7.3 Manual Rescue Procedure

> 
> ⚠️ **Only trained maintenance personnel should perform rescue operations.**

1. **Stop the system** — inform and reassure passengers.
2. Insert the handwheel into position.
3. Operate the release lever **and** turn the handwheel simultaneously:
   - Pull lever → brake releases
   - Rotate handwheel → move car
   - Short-circuit motor phases for controlled slow movement
   - Match car floor level
4. **Release lever** → brake re-engages automatically
5. Open doors — evacuate passengers

> 
> 💡 Shorting motor phases creates dynamic braking — controls descent speed during manual operation.

---

## 8. OPERATION

### 8.1 Start-up

- Connect motor, brake, encoder, and thermal sensors per wiring diagrams.
- Connections must comply with all applicable codes and standards.

### 8.2 Operation Checks

Monitor continuously during operation — immediately shut down if:

- Excessive temperature rise
- Unusual noise or vibration
- Brake fails to operate correctly

### 8.3 Safety Gear Release

- Release via MGX75 motor — do not exceed **Imax** ratings in Table 2.
- If motor release fails — use mechanical methods.
- Counterweight balance greatly assists release — load/unload cab as needed.

---

## 9. TROUBLESHOOTING, MAINTENANCE AND REPAIR

### 9.1 General Rules

- Warranty-period faults — contact Montanari Service directly.
- **Do NOT disassemble motor on site.**
- Bearings are maintenance-free — no greasing needed.
- **NEVER** use high-pressure water for cleaning.
- Use only genuine Montanari spare parts — non-approved parts void warranty.
- Always lock out/tag out power during service.

### 9.2 Diagnostic Table

Table

| Problem | Possible Cause | Solution |
| --- | --- | --- |
| **Motor will not start** | Motor phases reversed | Check phase sequence |
|  | Incorrect inverter parameters | Verify inverter configuration |
|  | Inverter faulty | Replace inverter |
|  | Mechanical seizure | Contact Montanari Service |
|  | Loose electrical connections | Tighten all connections |
| **Brake inoperative** | Incorrect brake supply voltage | Check brake power (104 V DC) |
|  | Brake coil or mechanism failed | Contact Montanari Service |
| **Overheating** | Fan not running/broken | Replace cooling fan |
|  | Fan power incorrect (230 V AC) | Check fan supply |
|  | PTC thermal sensor failed | Contact Montanari Service |
|  | Incorrect inverter tuning | Check acceleration/deceleration times |
| **Noise / Vibration** | Misalignment with deflector sheave | Realign machine |
|  | Encoder fault or loose connection | Check/replace encoder |
|  | Incorrect inverter settings | Review parameters |
|  | Bearing damage | Contact Montanari Service |

### 9.3 Maintenance Schedule

- **Clean** — brush away dust/debris; do NOT pressure wash.
- **Inspect** — brake operation, mounting bolts, cables, connections.
- **Check** — fan operation, temperature sensors, vibration levels.
- **Lubrication** — none required — bearings are lifetime-sealed.

---

## 10. SPARE PARTS

### Ordering Information

When ordering, provide:

- Machine serial number / order number
- Part code and description
- Quantity required

📧 **Email:** service@montanarigiulio.com

> 
> ⚠️ Use only genuine Montanari replacement parts. Non-original parts are untested, may compromise safety, and void warranty coverage.