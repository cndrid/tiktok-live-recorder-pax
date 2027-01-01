# Penjaga lokal (local keepalive guard)

Terpasang 31 Des 2026. Timer systemd `pax-local-guard.timer` menjalankan
`guard.sh` tiap 60 detik: watchdog perekam TikTok + kesehatan Catatin.
Tanpa cron agent, tanpa token AI. Cron gabungan 10 menit tetap jalan
sebagai jalur pemulihan/alert.

- Unit kanonis di folder ini; salinan aktif di `/etc/systemd/system/`
  (hilang saat VM diganti). Pasang ulang: `bash install.sh`
- `KillMode=process` wajib: tanpa itu systemd membunuh perekam/Catatin
  yang di-start guard saat oneshot selesai.
- Anak proses tidak boleh mewarisi fd lock guard (`9>&-`), kalau tidak
  flock tertahan dan guard berikutnya diam-diam keluar.
- Proxy egress dipakai tanpa kredensial (terverifikasi 31 Des 2026);
  service systemd tidak mewarisi kredensial proxy per-shell.
- Log: `logs/guard.log` (boot_id + uptime tiap menit, dibatasi ~1 MB).
