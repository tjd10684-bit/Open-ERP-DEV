# Shop server hardware

**Status (2026-12-25):** Assembled and running. The first software install (Ubuntu 24.04.5,
PostgreSQL 17 and the Open ERP API) passed with a training copy of the workspace; see
[Notes from the first install](#notes-from-the-first-install). The parts list below is still
order-confirmed rather than checked part by part. This is our reference build for the Open ERP
application API and PostgreSQL pilot, not a minimum hardware specification for Open ERP.

## Confirmed orders

| Component | Model ordered | Specification |
| --- | --- | --- |
| CPU | [AMD Ryzen 7 7700X](https://www.amd.com/en/products/processors/desktops/ryzen/7000-series/amd-ryzen-7-7700x.html) | 8 cores, 16 threads, integrated Radeon graphics; the listing shows renewed condition |
| Motherboard | [ASUS ProArt B850-CREATOR WIFI NEO](https://www.asus.com/uk/motherboards-components/motherboards/proart/proart-b850-creator-wifi-neo/) | AM5, ATX, DDR5 |
| Memory | [TEAMGROUP T-CREATE EXPERT DDR5](https://www.teamgroupinc.com/en/product-detail/memory/T-CREATE/expert-u-dimm-ddr5-black/expert-u-dimm-ddr5-black-CTCED564G6000HC38JDC01/) | 64 GB kit (2 x 32 GB), rated DDR5-6000 CL38; operating speed not yet verified |
| Main SSD | [TEAMGROUP MP44Q 1 TB](https://www.teamgroupinc.com/en/product-detail/ssd/TEAMGROUP/mp44q/mp44q-TM8FFD001T0C101/) | M.2 2280, PCIe 4.0 NVMe |
| CPU cooler | [Noctua NH-U12S redux](https://noctua.at/en/products/nh-u12s-redux) | 158 mm single-tower cooler with AM5 mounting support |
| Case | [Antec P7S](https://www.antec.com/product/case/p7s) | ATX mid-tower; three front and one rear 120 mm PWM fans included |
| Power supply | [MSI MAG A750GL PCIE5](https://www.msi.com/Power-Supply/MAG-A750GL-PCIE5/Specification) | 750 W, 80 PLUS Gold, fully modular |

These are order-confirmed models, not hardware detected on a running server. The case lists
175 mm of CPU cooler clearance, so the 158 mm cooler fits on paper; check the fit at assembly.

## Not yet confirmed

| Component | Status |
| --- | --- |
| UPS | CyberPower 1000 VA was discussed. Purchase and exact model are not confirmed. |
| External backup drive | A 1-2 TB USB drive was discussed. Purchase, model and capacity are not confirmed. |

## First power-on checks

- [ ] Match the delivered part labels to the list and resolve the unconfirmed items.
- [ ] Check that the CPU cooler and case fans are fitted and running. In firmware, verify the CPU,
  both memory modules (64 GB total) and the SSD. Start with default memory settings before testing
  any EXPO profile; the kit's rated speed is not an assembled-system result.
- [ ] Verify the server stays stable and temperatures stay in range under a representative load.
  If a UPS is fitted, verify that it can trigger a clean shutdown before relying on it.
- [ ] Follow the [PostgreSQL server setup draft](./postgresql-server.md) for network checks and
  a database backup and restore test using training data. The
  [Linux server install guide](./linux-server-install.md) walks through the software install.
  The backup and restore test with training data passed on 2026-12-25. Of the network checks,
  Tailscale works from a shop PC and from a remote tester's PC outside the shop (2026-12-27);
  the phone tests are still open.

## Notes from the first install

From the first install on 2026-12-25:

- **Network ports:** the board's two Realtek RTL8126 5 Gb ports need Ubuntu's HWE kernel. The
  standard 24.04 kernel finds no wired connection, so choose **Ubuntu Server with the HWE
  kernel** when starting the installer
  ([Linux guide, step 1](./linux-server-install.md#1-install-ubuntu-server)). The server uses
  one port, with an address reserved in the Deco app. The built-in Wi-Fi isn't used.
- **Firmware:** the SSD shows in the firmware settings, and **Restore AC Power Loss** is set to
  **Power On**. A USB stick plugged in while the firmware settings are open doesn't appear in
  the F8 boot menu until the next restart.
- **Software:** Ubuntu 24.04.5 LTS, PostgreSQL 17 and the Open ERP API as a service. A backup
  started by hand from the backup service restored into a scratch database with the same tables
  and record counts as the original. The API came back by itself about a minute after a
  restart.

## Optional Edgar hardware

No Edgar GPU was ordered for the initial build. A Tesla T4 and dedicated ducted cooling were
discussed for a later Edgar pilot. Neither is part of the confirmed hardware list. Validate the
GPU cooling separately under sustained load before relying on it for unattended operation.
