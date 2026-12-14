"""Configuration loaded from environment variables."""

import os
from typing import List


class Config:
    """Application configuration read from environment variables."""

    def __init__(self) -> None:
        self.FIREBASE_CREDENTIALS_PATH: str = os.getenv(
            "FIREBASE_CREDENTIALS_PATH", ""
        )
        self.GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
        self.GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

        self.MODEL_DIR: str = os.getenv("MODEL_DIR", "models")
        self.MODEL_FILE: str = os.getenv("MODEL_FILE", "best_weights.pt")
        # Muat model di latar belakang saat server start, supaya request
        # pertama tidak menanggung ~8 detik pemuatan model.
        self.PRELOAD_MODEL: bool = os.getenv("PRELOAD_MODEL", "false").lower() in (
            "1", "true", "yes",
        )
        # Endpoint diagnostik /api/v1/cek (probabilitas mentah). Mati di produksi.
        self.DEBUG_INFERENCE: bool = os.getenv("DEBUG_INFERENCE", "false").lower() in (
            "1", "true", "yes",
        )
        # Prevalensi bully di pesan nyata hanya ~1-2%, jadi ambang 0.5
        # menghasilkan banyak alert palsu dan orang tua berhenti membaca
        # notifikasi. Tapi 0.7 terlalu ketat: pada uji perangkat 2026-11-10,
        # perundungan terselubung ("Baju lo bagus banget deh, pinter ya pilih
        # model yang bisa nutupin perut gendut") hanya mencapai 0.623 dan ikut
        # terbuang, padahal model sudah benar melabelinya bully. Sindiran dan
        # sarkasme cenderung berskor menengah, bukan ekstrem.
        #
        # NILAI INI SUDAH DALAM RUANG PROBABILITAS TERKALIBRASI (lihat
        # classifier.py TEMPERATURE=0.548). 0.6770 adalah konversi dari ambang
        # mentah 0.6 (logit_cutoff / T lalu sigmoid), dipilih supaya keputusan
        # alert IDENTIK dengan sebelum kalibrasi diterapkan -- recall=0.712,
        # fpr=0.072, presisi=0.879 (test n=1347). JANGAN ubah salah satu
        # (TEMPERATURE atau BULLY_THRESHOLD) tanpa mengubah yang lain.
        #
        # Ini LANTAI ambang: di bawahnya pesan dibuang untuk semua orang tua.
        # Ambang sebenarnya dipilih tiap orang tua (lihat THRESHOLD_LEVELS).
        self.BULLY_THRESHOLD: float = float(os.getenv("BULLY_THRESHOLD", "0.6770"))

        # Tingkat ambang yang bisa dipilih orang tua di Pengaturan, dalam
        # ruang probabilitas terkalibrasi yang sama dengan BULLY_THRESHOLD.
        #   ketat   -> peringatan paling banyak (juga yang skornya menengah)
        #   sedang  -> keseimbangan; DEFAULT
        #   longgar -> hanya yang model sangat yakin, alarm palsu paling sedikit
        # "Ketat" sengaja = BULLY_THRESHOLD sehingga perilakunya sama dengan
        # sebelum fitur ini ada. Nilai yang sama ada di app Flutter
        # (lib/core/alert_sensitivity.dart): ubah keduanya bersamaan.
        self.THRESHOLD_LEVELS: dict = {
            "ketat": self.BULLY_THRESHOLD,
            "sedang": 0.80,
            "longgar": 0.90,
        }
        self.DEFAULT_THRESHOLD_LEVEL: str = "sedang"

        raw_packages = os.getenv(
            "MONITORED_PACKAGES",
            "com.whatsapp,com.whatsapp.w4b,com.instagram.android,"
            "org.telegram.messenger,org.telegram.messenger.web,"
            "com.zhiliaoapp.musically,com.ss.android.ugc.trill",
        )
        self.MONITORED_PACKAGES: List[str] = [
            p.strip() for p in raw_packages.split(",") if p.strip()
        ]

        self.RATE_LIMIT_CLASSIFY: str = os.getenv("RATE_LIMIT_CLASSIFY", "30/minute")
        # Kode pairing hanya 6 digit: batasi tebakan per akun dan per IP.
        self.RATE_LIMIT_PAIRING_UID: str = os.getenv(
            "RATE_LIMIT_PAIRING_UID", "10/minute;60/hour"
        )
        self.RATE_LIMIT_PAIRING_IP: str = os.getenv(
            "RATE_LIMIT_PAIRING_IP", "30/minute;200/hour"
        )
        self.LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
