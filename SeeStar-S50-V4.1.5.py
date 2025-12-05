#!/usr/bin/env python3
"""
SeeStar S50 Astrophotography Processing Pipeline V4.1.3
COMPLETE VERSION - All features from V4.1.1 + Windows compatibility fixes from V4.1.2
- Fixed: Missing imports (time, traceback, numpy, astropy)
- Fixed: Removed duplicate validate_tool_paths function
- Fixed: Windows-compatible Siril script execution (no bash heredoc)
- Fixed: Config class indentation
- Added: Complete GUI with all controls from V4.1.1
- Added: Preset management system (save/load)
- Added: Target type presets (Galaxy, Nebula, Planetary, etc.)
- Added: All 12 processing stages
Flow:
Black frame / filename rejection (your _stage_black_frame_detection) on raw lights/*.fit*.
lights (raw) → lights (sequence) → pp_lights (calibrated, RGB/CFA) → r_pp_lights → stacked_light (RGB stack).
Convert + calibrate + plate-solve:
convert lights -out="process" → lights sequence.
calibrate lights -cfa -equalize_cfa [-debayer] → pp_lights.
seqplatesolve pp_lights ....
Register pp_lights → r_pp_lights.
Stack r_pp_lights → stacked_light (RGB stack).
GraXpert on stacked_light → stacked_bg_extracted in process/ and copied to root.
Color calibration (SPCC/PCC) on stacked_bg_extracted in working dir.
StarNet, Cosmic Clarity, optional GraXpert pass 2, recombination, stretch, QA as before.
"""
from __future__ import annotations
import os
import argparse
import sys
import subprocess
import json
import logging
import time
import traceback
import tempfile
from pathlib import Path
from datetime import datetime
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext, simpledialog
import threading
from typing import Optional, Dict, List, Tuple
import re
import shutil

# Scientific libraries
try:
    import numpy as np
    from astropy.io import fits
except ImportError as e:
    print(f"ERROR: Required scientific libraries not found: {e}")
    print("Please install: pip install numpy astropy")
    sys.exit(1)

# ================================================================
# CONFIGURATION AND CONSTANTS
# ================================================================

def run_command(
    cmd: List[str],
    logger: ProcessingLogger,
    timeout: int = 600,
    check: bool = True,
    cwd: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Execute external command with error handling.
    Returns: (success: bool, output: str)
    """
    try:
        logger.info(
            f"Executing: {' '.join(str(c) for c in cmd)}"
            + (f" (cwd={cwd})" if cwd else "")
        )
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
            cwd=cwd,  # honor requested working directory
        )
        logger.info("Command completed successfully")
        return True, result.stdout

    except subprocess.TimeoutExpired:
        logger.error(f"Command timed out after {timeout}s")
        return False, ""

    except subprocess.CalledProcessError as e:
        logger.error(f"Command failed with exit code {e.returncode}")
        logger.error(f"stderr: {e.stderr}")
        return False, e.stderr

    except Exception as e:
        logger.error(f"Unexpected error: {str(e)}")
        return False, str(e)
        
        
class Config:
    """Global configuration settings"""

    # Default tool paths (Windows) - Update these for your system
    DEFAULT_SIRIL_PATH = r"C:\Program Files\SiriL\bin\siril-cli.exe"
    DEFAULT_GRAXPERT_PATH = r"C:\Users\kiran\Downloads\GraXpert\GraXpert.exe"
    DEFAULT_STARNET_PATH = r"C:\Users\kiran\Downloads\StarNetv2CLI_Win\starnet++.exe"
    DEFAULT_STARNET_WEIGHTS = r"C:\Users\kiran\Downloads\StarNetv2CLI_Win\starnet2_weights.pb"
    DEFAULT_COSMIC_CLARITY_DENOISE_PATH = r"C:\Users\kiran\Downloads\CosmicClaritySuite_Windows\setiastrocosmicclarity_denoise.exe"
    DEFAULT_COSMIC_CLARITY_SHARPEN_PATH = r"C:\Users\kiran\Downloads\CosmicClaritySuite_Windows\setiastrocosmicclarity.exe"
    DEFAULT_COSMIC_CLARITY_SUPERRES_PATH = r"C:\Users\kiran\Downloads\CosmicClaritySuite_Windows\setiastrocosmicclarity_superres.exe"

    # Processing defaults
    DEFAULT_DRIZZLE_FACTOR = 1.5
    DEFAULT_PIXFRAC = 0.9
    BLACK_FRAME_THRESHOLD = 100  # ADU
    PLATE_SOLVE_RETRIES = 3
    BATCH_SIZE = 450  # Files per batch for RAM management
    # Quality selection for stacking
    FILTER_WFWHM = "90%"   # keep best 90% by weighted FWHM
    FILTER_ROUND = "90%"   # keep best 90% by roundness

    # Quality thresholds
    FWHM_WARNING_THRESHOLD = 5.0  # pixels
    ECCENTRICITY_WARNING_THRESHOLD = 0.7

    # Output formats
    OUTPUT_BIT_DEPTHS = [16]  # FITS, PNG, TIFF all 16-bit

    # Target-specific presets
    # Target-specific presets (Bortle 8/9 optimized)
    TARGET_PRESETS = {
        "Galaxy": {
            "use_starnet": True,
            "graxpert_strength": 0.1,
            "denoise_strength": 0.3,
            "stellar_amount": 0.4,
            "nonstellar_amount": 0.6,
            "stretch_bp": 0.02,
            "stretch_highlights": 15.0
        },
        "Nebula": {
            "use_starnet": False,
            "graxpert_strength": 0.1,
            "denoise_strength": 0.2,
            "stellar_amount": 0.3,
            "nonstellar_amount": 0.5,
            "stretch_bp": 0.02,
            "stretch_highlights": 15.0
        },
        "Planetary": {
            "use_starnet": False,
            "graxpert_strength": 0.05,
            "denoise_strength": 0.3,
            "stellar_amount": 0.6,
            "nonstellar_amount": 0.8,
            "stretch_bp": 0.0,
            "stretch_highlights": 12.0
        },
        "Cluster": {
            "use_starnet": False,
            "graxpert_strength": 0.1,
            "denoise_strength": 0.4,
            "stellar_amount": 0.5,
            "nonstellar_amount": 0.4,
            "stretch_bp": 0.0,
            "stretch_highlights": 12.0
        },
        "Custom": {
            "use_starnet": False,
            "graxpert_strength": 0.1,
            "denoise_strength": 0.4,
            "stellar_amount": 0.4,
            "nonstellar_amount": 0.4,
            "stretch_bp": 0.0,
            "stretch_highlights": 15.0
        }
    }

    def __init__(self):
        """Initialize configuration with default values"""
        # Basic settings
        self.target_name = "NGC2244-Rosetta-Nebuale"
        self.working_dir = os.path.expanduser("~")
        self.filter_type = "Broadband (S50 built-in UV/IR)"
        self.target_type = "Custom"

        # Tool paths
        self.siril_path = self.DEFAULT_SIRIL_PATH
        self.graxpert_path = self.DEFAULT_GRAXPERT_PATH
        self.starnet_path = self.DEFAULT_STARNET_PATH
        self.starnet_weights = self.DEFAULT_STARNET_WEIGHTS
        self.cosmic_clarity_sharpen_path = self.DEFAULT_COSMIC_CLARITY_SHARPEN_PATH
        self.cosmic_clarity_denoise_path = self.DEFAULT_COSMIC_CLARITY_DENOISE_PATH
        self.cosmic_clarity_superres_path = self.DEFAULT_COSMIC_CLARITY_SUPERRES_PATH
        self.cosmic_clarity_enabled = True
        self.stretch_before_cc = False
        
        # GAIA catalog path (auto-detect or user-specified)
        self.gaia_catalog_path = self._detect_gaia_path()
        
        # Processing options
        self.use_gpu = False
        self.use_spcc = False
        self.use_starnet = False  # NEW: Default OFF for nebulae
        self.graxpert_dual_pass = False
        self.use_superres = False
        self.use_drizzle = False
        self.keep_unsolved_frames = False  # NEW: keep unsolved platesolve frames (expert mode)
        self.keep_all_lights = False
        

        # Processing parameters (Bortle 8/9 optimized defaults)
        self.graxpert_smoothing = 0.1  # Changed from 0.7 to 0.1 for Pass 2
        self.cosmic_clarity_denoise_strength = 0.4  # Changed from 0.6 to 0.4
        self.cosmic_clarity_sharpen_amount = 0.5  # Changed from 0.7 to 0.5    
        self.cosmic_clarity_stellar_amount = 0.4  # NEW: separate stellar sharpening
        self.cosmic_clarity_nonstellar_amount = 0.4  # NEW: separate nonstellar sharpening        
        self.starnet_stride = None
        self.stretch_bp = 0.0
        self.stretch_highlights = 1.0

        # Advanced settings
        self.plate_solve_retries = 3
        self.black_frame_threshold = 100
        self.drizzle_factor = 1.2
        self.pixfrac = 0.9
        
        # GraXpert correction mode (background subtraction/division)
        self.graxpert_correction_mode = "Subtraction"  # or "Division"
    
    def _detect_gaia_path(self):
        """Auto-detect GAIA catalog path from Siril config or common locations."""
        # Try reading from Siril config file
        siril_config_paths = [
            Path.home() / "AppData/Local/siril/siril.cfg",  # Windows
            Path.home() / ".config/siril/siril.cfg",         # Linux
            Path.home() / "Library/Application Support/siril/siril.cfg",  # macOS
        ]
        
        for siril_config in siril_config_paths:
            if siril_config.exists():
                try:
                    with open(siril_config, 'r') as f:
                        for line in f:
                            if line.startswith("catalogue_gaia_astro"):
                                path = line.split("=", 1)[1].strip()
                                if path and Path(path).exists():
                                    return path
                except Exception:
                    pass
        
        # Fallback: check common locations (portable, no hardcoded usernames)
        common_paths = [
            # Windows
            Path.home() / "AppData/Local/siril/siril_cat1_healpix8_xpsamp",
            Path(os.environ.get("LOCALAPPDATA", "")) / "siril/siril_cat1_healpix8_xpsamp",
            
            # Linux
            Path.home() / ".local/share/siril/siril_cat1_healpix8_xpsamp",
            Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "siril/siril_cat1_healpix8_xpsamp",
            
            # macOS
            Path.home() / "Library/Application Support/siril/siril_cat1_healpix8_xpsamp",
        ]
        
        for path in common_paths:
            if path and path.exists() and path.is_dir() and any(path.glob("*.dat")):
                return str(path)
        
        return ""  # Not found
    
    def validate_tool_paths(self):
        """Validate that all required tool paths exist"""
        missing_tools = []

        if self.siril_path and not os.path.exists(self.siril_path):
            missing_tools.append(f"Siril CLI: {self.siril_path}")

        if self.graxpert_path and not os.path.exists(self.graxpert_path):
            missing_tools.append(f"GraXpert: {self.graxpert_path}")

        if self.starnet_path and not os.path.exists(self.starnet_path):
            missing_tools.append(f"StarNet2++: {self.starnet_path}")

        if self.starnet_weights and not os.path.exists(self.starnet_weights):
            missing_tools.append(f"StarNet2 Weights: {self.starnet_weights}")

        if self.cosmic_clarity_sharpen_path and not os.path.exists(self.cosmic_clarity_sharpen_path):
            missing_tools.append(f"Cosmic Clarity Sharpen: {self.cosmic_clarity_sharpen_path}")

        if self.cosmic_clarity_denoise_path and not os.path.exists(self.cosmic_clarity_denoise_path):
            missing_tools.append(f"Cosmic Clarity Denoise: {self.cosmic_clarity_denoise_path}")

        # Only require SuperRes binary if SuperRes is enabled
        if self.use_superres:
            if self.cosmic_clarity_superres_path and not os.path.exists(self.cosmic_clarity_superres_path):
                missing_tools.append(f"Cosmic Clarity SuperRes: {self.cosmic_clarity_superres_path}")
                
        if missing_tools:
            error_msg = "Missing or invalid tool paths:\n" + "\n".join(missing_tools)
            messagebox.showerror("Tool Path Error", error_msg)
            return False

        return True

    def apply_preset(self, preset_name: str):
        """Apply a target-specific preset"""
        if preset_name in self.TARGET_PRESETS:
            preset = self.TARGET_PRESETS[preset_name]
            self.use_starnet = preset.get("use_starnet", False)
            self.graxpert_smoothing = preset.get("graxpert_strength", 0.1)
            self.cosmic_clarity_denoise_strength = preset.get("denoise_strength", 0.4)
            self.cosmic_clarity_stellar_amount = preset.get("stellar_amount", 0.4)
            self.cosmic_clarity_nonstellar_amount = preset.get("nonstellar_amount", 0.4)
            self.stretch_bp = preset.get("stretch_bp", 0.0)
            self.stretch_highlights = preset.get("stretch_highlights", 15.0)
            self.target_type = preset_name

    def save_preset(self, filepath: str):
        """Save current configuration to JSON file"""
        preset_data = {
            # Basic
            "target_name": self.target_name,
            "filter_type": self.filter_type,
            "target_type": self.target_type,
            "working_dir": self.working_dir,

            # Tool paths
            "siril_path": self.siril_path,
            "graxpert_path": self.graxpert_path,
            "starnet_path": self.starnet_path,
            "starnet_weights": self.starnet_weights,
            "cosmic_clarity_denoise_path": self.cosmic_clarity_denoise_path,
            "cosmic_clarity_sharpen_path": self.cosmic_clarity_sharpen_path,
            "cosmic_clarity_superres_path": self.cosmic_clarity_superres_path,
            "gaia_catalog_path": self.gaia_catalog_path,

            # Processing options
            "use_gpu": self.use_gpu,
            "use_spcc": self.use_spcc,
            "use_starnet": getattr(self, "use_starnet", False),
            "graxpert_dual_pass": self.graxpert_dual_pass,
            "use_superres": self.use_superres,
            "use_drizzle": self.use_drizzle,

            # Processing parameters
            "graxpert_smoothing": self.graxpert_smoothing,
            "graxpert_correction_mode": getattr(self, "graxpert_correction_mode", "Subtraction"),
            "cosmic_clarity_denoise_strength": self.cosmic_clarity_denoise_strength,
            "cosmic_clarity_sharpen_amount": self.cosmic_clarity_sharpen_amount,
            "cosmic_clarity_stellar_amount": getattr(self, "cosmic_clarity_stellar_amount", 0.4),
            "cosmic_clarity_nonstellar_amount": getattr(self, "cosmic_clarity_nonstellar_amount", 0.4),
            "stretch_bp": self.stretch_bp,
            "stretch_highlights": self.stretch_highlights,

            # Advanced
            "plate_solve_retries": self.plate_solve_retries,
            "black_frame_threshold": self.black_frame_threshold,
            "drizzle_factor": self.drizzle_factor,
            "pixfrac": self.pixfrac,

            # Housekeeping
            "cleanup_files": getattr(self, 'cleanup_files', False),
            "keep_unsolved_frames": getattr(self, "keep_unsolved_frames", False),
        }
        
        try:
            with open(filepath, 'w') as f:
                json.dump(preset_data, f, indent=4)
            return True
        except Exception as e:
            print(f"Error saving preset: {e}")
            return False

    def load_preset(self, filepath: str):
        """Load configuration from JSON file"""
        try:
            with open(filepath, 'r') as f:
                preset_data = json.load(f)
            
            # Basic
            self.target_name = preset_data.get("target_name", self.target_name)
            self.filter_type = preset_data.get("filter_type", self.filter_type)
            self.target_type = preset_data.get("target_type", self.target_type)
            self.working_dir = preset_data.get("working_dir", self.working_dir)

            # Tool paths
            self.siril_path = preset_data.get("siril_path", self.siril_path)
            self.graxpert_path = preset_data.get("graxpert_path", self.graxpert_path)
            self.starnet_path = preset_data.get("starnet_path", self.starnet_path)
            self.starnet_weights = preset_data.get("starnet_weights", self.starnet_weights)
            self.gaia_catalog_path = preset_data.get("gaia_catalog_path", self._detect_gaia_path())
            self.cosmic_clarity_denoise_path = preset_data.get(
                "cosmic_clarity_denoise_path", self.cosmic_clarity_denoise_path
            )
            self.cosmic_clarity_sharpen_path = preset_data.get(
                "cosmic_clarity_sharpen_path", self.cosmic_clarity_sharpen_path
            )
            self.cosmic_clarity_superres_path = preset_data.get(
                "cosmic_clarity_superres_path", self.cosmic_clarity_superres_path
            )

            # Processing options
            self.use_gpu = preset_data.get("use_gpu", self.use_gpu)
            self.use_spcc = preset_data.get("use_spcc", self.use_spcc)
            self.use_starnet = preset_data.get("use_starnet", False)
            self.graxpert_dual_pass = preset_data.get("graxpert_dual_pass", self.graxpert_dual_pass)
            self.use_superres = preset_data.get("use_superres", self.use_superres)
            self.use_drizzle = preset_data.get("use_drizzle", self.use_drizzle)
            self.keep_unsolved_frames = preset_data.get(
                "keep_unsolved_frames", getattr(self, "keep_unsolved_frames", False)
                )

            # Processing parameters
            self.graxpert_smoothing = preset_data.get("graxpert_smoothing", self.graxpert_smoothing)
            self.graxpert_correction_mode = preset_data.get(
                "graxpert_correction_mode",
                getattr(self, "graxpert_correction_mode", "Subtraction")
            )
            self.cosmic_clarity_denoise_strength = preset_data.get(
                "cosmic_clarity_denoise_strength", self.cosmic_clarity_denoise_strength
            )
            self.cosmic_clarity_sharpen_amount = preset_data.get(
                "cosmic_clarity_sharpen_amount", self.cosmic_clarity_sharpen_amount
            )
            self.cosmic_clarity_stellar_amount = preset_data.get(
                "cosmic_clarity_stellar_amount", 0.4
            )
            self.cosmic_clarity_nonstellar_amount = preset_data.get(
                "cosmic_clarity_nonstellar_amount", 0.4
            )
            self.stretch_bp = preset_data.get("stretch_bp", self.stretch_bp)
            self.stretch_highlights = preset_data.get("stretch_highlights", self.stretch_highlights)

            # Advanced
            self.plate_solve_retries = preset_data.get("plate_solve_retries", self.plate_solve_retries)
            self.black_frame_threshold = preset_data.get("black_frame_threshold", self.black_frame_threshold)
            self.drizzle_factor = preset_data.get("drizzle_factor", self.drizzle_factor)
            self.pixfrac = preset_data.get("pixfrac", self.pixfrac)

            # Housekeeping
            self.cleanup_files = preset_data.get("cleanup_files", getattr(self, 'cleanup_files', False))
            
            return True
            
        except Exception as e:
            print(f"Error loading preset: {e}")
            return False


# ================================================================
# LOGGING SETUP
# ================================================================

class ProcessingLogger:
    """Centralized logging for all processing operations"""

    def __init__(self, log_dir: Path):
        """Initialize logger with proper directory structure"""
        self.log_dir = Path(log_dir)

        # Create logs subdirectory
        logs_dir = self.log_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)

        # Create timestamped log file
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_file = logs_dir / f"processing_{timestamp}.log"

        # Configure logging
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler(self.log_file, mode='w', encoding='utf-8'),
                logging.StreamHandler(sys.stdout)
            ]
        )

        self.logger = logging.getLogger(__name__)
        self.logger.info(f"Logging initialized: {self.log_file}")

    def info(self, message: str):
        self.logger.info(message)

    def warning(self, message: str):
        self.logger.warning(message)

    def error(self, message: str):
        self.logger.error(message)

    def critical(self, message: str):
        self.logger.critical(message)


# ================================================================
# UTILITY FUNCTIONS
# ================================================================
            

def validate_file_exists(filepath: Path, logger: ProcessingLogger) -> bool:
    """Validate that a file exists and is readable"""
    if not filepath.exists():
        logger.error(f"File not found: {filepath}")
        return False
    if not filepath.is_file():
        logger.error(f"Not a file: {filepath}")
        return False
    if filepath.stat().st_size == 0:
        logger.warning(f"File is empty: {filepath}")
        return False
    return True


def create_siril_script(commands: List[str], script_path: Path) -> bool:
    """
    Create a Siril script file (.ssf) with given commands.
    Adds a 'requires' line so Siril 1.4.x will actually run the script body.
    """
    try:
        required_version = "1.3.6"  # fine for 1.4.0-beta3

        with open(script_path, 'w', encoding='utf-8') as f:
            # This is the missing piece:
            f.write(f"requires {required_version}\n")
            for cmd in commands:
                f.write(cmd + '\n')
        return True
    except Exception as e:
        print(f"Error creating Siril script: {e}")
        return False


def run_siril_script(script_path: Path, logger: ProcessingLogger,
                     siril_cli_path: str = "siril-cli") -> Tuple[bool, str]:
    """
    Execute a Siril script file using siril-cli
    Windows-compatible method
    """
    try:
        cmd = [siril_cli_path, "-s", str(script_path)]
        logger.info(f"Running Siril script: {script_path}")

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600
        )

        if result.returncode == 0:
            logger.info("Siril script completed successfully")
            return True, result.stdout
        else:
            logger.error(f"Siril script failed with code {result.returncode}")
            logger.error(f"stderr: {result.stderr}")
            return False, result.stderr

    except Exception as e:
        logger.error(f"Error running Siril script: {str(e)}")
        return False, str(e)


# ================================================================
# PROCESSING PIPELINE
# ================================================================

class ProcessingPipeline:
    """Main processing pipeline for astrophotography workflow"""

    def __init__(self, config: Config, progress_callback=None):
        self.config = config
        self.logger = self._setup_logging()
        self.current_stage = 0
        self.total_stages = 14
        self.temp_dir = Path(tempfile.mkdtemp(prefix="siril_scripts_"))
        self.progress_callback = progress_callback

    def __del__(self):
        """Cleanup temporary directory"""
        try:
            if hasattr(self, 'temp_dir') and self.temp_dir.exists():
                shutil.rmtree(self.temp_dir)
        except:
            pass

    def _setup_logging(self):
        """Setup logging configuration"""
        log_dir = os.path.join(self.config.working_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = os.path.join(log_dir, f"processing_{timestamp}.log")

        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler(log_file),
                logging.StreamHandler()
            ]
        )

        return logging.getLogger(__name__)
        
    def _find_existing_fits(self, directory: Path, basename: str) -> Optional[Path]:
        """
        Return first existing FITS file with .fit or .fits for given basename, or None.
        """
        for ext in (".fit", ".fits"):
            candidate = directory / f"{basename}{ext}"
            if candidate.exists():
                return candidate
        return None    
    
    
    def _filter_unsolved_pp_lights(self, process_dir: Path) -> bool:
        """
        After seqplatesolve, remove frames that did not get a WCS solution
        (no CRVAL1/CRVAL2 in header). This ensures registration/stack use
        only solved frames.

        Returns True on success, False if everything is unsolved or on error.
        """
        pp_files = sorted(process_dir.glob("pp_lights_*.fit*"))
        if not pp_files:
            self.logger.error(
                f"No pp_lights_* FITS files found in {process_dir} after plate solving."
            )
            return False

        solved: List[Path] = []
        unsolved: List[Path] = []

        for f in pp_files:
            has_wcs = False
            try:
                with fits.open(f) as hdul:
                    hdr = hdul[0].header
                # Simple, robust WCS presence check
                if "CRVAL1" in hdr and "CRVAL2" in hdr:
                    has_wcs = True
            except Exception as e:
                self.logger.warning(
                    f"Could not inspect FITS header for {f.name}: {e}. Marking as UNSOLVED."
                )
                has_wcs = False

            if has_wcs:
                solved.append(f)
            else:
                unsolved.append(f)

        total = len(pp_files)
        self.logger.info(
            f"Plate-solve WCS check: {len(solved)} solved, "
            f"{len(unsolved)} unsolved out of {total} pp_lights frames."
        )

        if not solved:
            self.logger.error(
                "All pp_lights frames appear UNSOLVED (no WCS); cannot continue."
            )
            return False

        if not unsolved:
            self.logger.info("All pp_lights frames have WCS; no filtering needed.")
            return True

        # Move unsolved frames (and any sidecar .wcs) to rejected_unsolved/
        rejected_dir = process_dir / "rejected_unsolved"
        rejected_dir.mkdir(exist_ok=True)

        for f in unsolved:
            dest = rejected_dir / f.name
            try:
                shutil.move(str(f), str(dest))
                self.logger.info(f"Moved UNSOLVED frame to rejected_unsolved/: {f.name}")
            except Exception as e:
                self.logger.error(f"Failed to move unsolved frame {f} -> {dest}: {e}")
                return False

            # Move any matching .wcs sidecar file
            wcs_file = process_dir / f"{f.stem}.wcs"
            if wcs_file.exists():
                try:
                    shutil.move(str(wcs_file), str(rejected_dir / wcs_file.name))
                    self.logger.info(
                        f"Moved WCS sidecar for unsolved frame to rejected_unsolved/: "
                        f"{wcs_file.name}"
                    )
                except Exception as e:
                    self.logger.warning(
                        f"Failed to move WCS sidecar {wcs_file} for unsolved frame {f}: {e}"
                    )

        # Remove existing .seq so Siril rebuilds sequence from remaining (solved) frames
        for seq_name in ("pp_lights.seq", "pp_lights_.seq"):
            seq_path = process_dir / seq_name
            if seq_path.exists():
                try:
                    seq_path.unlink()
                    self.logger.info(
                        f"Deleted sequence file {seq_path} so Siril will rebuild it "
                        "from solved frames only."
                    )
                except Exception as e:
                    self.logger.warning(f"Failed to delete sequence file {seq_path}: {e}")

        self.logger.info(
            f"After removing unsolved frames, {len(solved)} pp_lights remain in {process_dir} "
            "for registration and stacking."
        )
        return True
    

    def run(self):
        """Execute the complete processing pipeline"""
        try:
            self.logger.info("="*60)
            self.logger.info("Starting Astrophotography Processing Pipeline V4.1.4")
            self.logger.info(f"Target: {self.config.target_name}")
            self.logger.info(f"Bortle 8/9 Optimized: Per-frame background extraction")
            self.logger.info("="*60)

            if not self.config.validate_tool_paths():
                return False

            # Stage 1: Black Frame Detection
            if not self._stage_black_frame_detection():
                return False

            # Stage 2: Convert + Calibrate ONLY (NO plate solve yet)
            if not self._stage_convert_calibrate():
                return False

            # Stage 3: Background Extraction (BEFORE plate solve)
            if not self._stage_background_extraction():
                return False

            # Stage 4: Plate Solve (AFTER background extraction)
            if not self._stage_plate_solve_bkg():
                return False

            # Stage 5: Registration
            if not self._stage_registration():
                return False

            # Stage 6: Apply Registration
            if not self._stage_apply_registration():
                return False

            # Stage 7: Stacking
            if not self._stage_stacking():
                return False

            # Stage 8: Color Calibration
            if not self._stage_color_calibration():
                return False

            # Stage 9: Star Removal
            if not self._stage_star_removal():
                return False
            self._stage_pre_stretch()  # NEW: Optional pre-stretch
            # Stage 10: Cosmic Clarity
            if not self._stage_cosmic_clarity():
                return False

            # Stage 10.5: Sync stars.fit dimensions with starless.fit
            if not self._stage_sync_stars_dimensions():
                return False

            # Stage 11: GraXpert Pass 2 (Optional)
            if not self._stage_graxpert_pass2():
                return False
                
            # Stage 12: Recombine Stars
            if not self._stage_recombine_stars():
                return False

            # Stage 13: Final Stretch
            if not self._stage_final_stretch():
                return False

            # Stage 14: Quality Analysis
            if not self._stage_quality_analysis():
                return False

            self.logger.info("="*60)
            self.logger.info("Processing Pipeline V4.1.4 Completed Successfully!")
            self.logger.info("="*60)

            return True

        except Exception as e:
            self.logger.error(f"Pipeline failed: {str(e)}")
            self.logger.error(traceback.format_exc())
            return False

    def _update_progress(self, stage_name):
        """Update progress counter"""
        self.current_stage += 1
        progress_pct = int((self.current_stage / self.total_stages) * 100)
        self.logger.info(f"\n[Stage {self.current_stage}/{self.total_stages}] {stage_name} ({progress_pct}%)")
        
        if self.progress_callback:
            self.progress_callback(self.current_stage, self.total_stages, stage_name)

    def _run_siril_commands(self, commands: List[str], description: str) -> bool:
        """Execute Siril commands via script file (Windows-compatible)"""
        self.logger.info(f"Executing: {description}")

        # Create temporary script file
        script_file = self.temp_dir / f"script_{int(time.time())}.ssf"

        if not create_siril_script(commands, script_file):
            self.logger.error("Failed to create Siril script")
            return False

        cmd = [self.config.siril_path, "-s", str(script_file)]
        self.logger.info(f"Running Siril: {' '.join(cmd)}")

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=1800,
            )
        except Exception as e:
            self.logger.error(f"Siril execution error: {e}")
            try:
                script_file.unlink()
            except Exception:
                pass
            return False
        #finally:
        #    try:
        #        script_file.unlink()
        #    except Exception:
        #        pass

        if result.stdout:
            self.logger.info(f"Siril STDOUT:\n{result.stdout}")
        if result.stderr:
            self.logger.info(f"Siril STDERR:\n{result.stderr}")

        if result.returncode != 0:
            self.logger.error(f"Siril exited with code {result.returncode}")
            return False

        return True
        
        
    def _setup_output_directory(self):
        """Create timestamped output directory"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.output_dir = os.path.join(self.config.working_dir, "outputs", f"run_{timestamp}")  # Done.. Use self.config.working_dir
        os.makedirs(self.output_dir, exist_ok=True)
        self.logger.info(f"Output directory: {self.output_dir}")  # Done.. Use self.logger.info
        return self.output_dir
        
    def _get_output_dir(self):
        """Get or create the output directory for final results."""
        if not hasattr(self, 'output_dir') or not self.output_dir:
            self.output_dir = self._setup_output_directory()
        return Path(self.output_dir)

    def cleanup_previous_runs(self, delete_process: bool = True):
        """Remove all previous runs (outputs) and optionally process/ directory."""
        # Delete outputs/ completely
        outputs_dir = Path(self.config.working_dir) / "outputs"
        if outputs_dir.exists():
            try:
                shutil.rmtree(outputs_dir)
                self.logger.info(f"Deleted all previous outputs under {outputs_dir}")
            except Exception as e:
                self.logger.warning(f"Failed to delete outputs dir {outputs_dir}: {e}")

        # Delete process/ from last run
        if delete_process:
            process_dir = Path(self.config.working_dir) / "process"
            if process_dir.exists():
                try:
                    shutil.rmtree(process_dir)
                    self.logger.info(f"Deleted previous process directory: {process_dir}")
                except Exception as e:
                    self.logger.warning(f"Failed to delete process dir {process_dir}: {e}")


    def _get_lights_directory(self):
        """Find the lights directory within working directory"""
        lights_dir = Path(self.config.working_dir) / "lights"
        
        if lights_dir.exists() and lights_dir.is_dir():
            self.logger.info(f"Found lights directory: {lights_dir}")
            return lights_dir
        else:
            self.logger.warning(f"No 'lights' folder found in {self.config.working_dir}")
            self.logger.info(f"Using working directory directly: {self.config.working_dir}")
            return Path(self.config.working_dir)

    def _stage_convert_calibrate(self):
        """
        Stage 2: Convert raw lights to a Siril sequence and calibrate (CFA + debayer).
        NO plate solving yet - that happens AFTER background extraction.
        """
        self._update_progress("Convert & Calibrate")

        work_dir = Path(self.config.working_dir)
        lights_dir = work_dir / "lights"

        if not lights_dir.exists() or not lights_dir.is_dir():
            self.logger.error(f"No 'lights' directory found under {work_dir}")
            return False

        fits_files = list(lights_dir.glob("*.fit*"))
        if not fits_files:
            self.logger.error(f"No FITS files found in {lights_dir}")
            return False

        self.logger.info(f"Found {len(fits_files)} FITS files in {lights_dir}")

        process_dir = work_dir / "process"
        process_dir.mkdir(parents=True, exist_ok=True)

        # Always use -cfa -equalize_cfa for OSC CFA data.
        # Only add -debayer when drizzle is OFF (drizzle handles CFA internally).
        cal_cmd = "calibrate lights -cfa -equalize_cfa"
        if not self.config.use_drizzle:
            cal_cmd += " -debayer"

        # Siril script:
        # 1) In lights/, convert all FITS into sequence 'lights' in ../process
        # 2) In process/, calibrate -> pp_lights
        # NO PLATE SOLVING YET
        commands = [
            f'cd "{lights_dir}"',
            "convert lights -out=../process",
            f'cd "{process_dir}"',
            cal_cmd,
            "close",
        ]

        success = self._run_siril_commands(
            commands, "Convert and calibrate to pp_lights"
        )

        if not success:
            self.logger.error("Convert/calibrate failed")
            return False

        # Verify pp_lights_* files were created
        pp_lights_files = list(process_dir.glob("pp_lights_*.fit*"))
        if not pp_lights_files:
            self.logger.error(
                f"No pp_lights_*.fit* files found in {process_dir} after calibration."
            )
            return False

        self.logger.info(
            f"pp_lights sequence contains {len(pp_lights_files)} frames in {process_dir}"
        )
        self.logger.info("Convert + calibration completed successfully")
        return True

    def _stage_black_frame_detection(self):
        """
        Stage 2: Detect black / filename‑failed frames.
        Behavior:
          - If config.keep_all_lights == True:
              * Only LOG which frames would have been rejected.
              * Do NOT move or delete anything.
          - If config.keep_all_lights == False:
              * Move failed/black frames into lights/rejected/.
        """
        self._update_progress("Black Frame / Failed Frame Rejection")

        black_frames = []
        failed_frames = []

        try:
            lights_dir = self._get_lights_directory()
            fits_files = sorted(lights_dir.glob("*.fit*"))

            self.logger.info(f"Pre-checking {len(fits_files)} FITS files in {lights_dir}")
            self.logger.info(
                f"keep_all_lights = {getattr(self.config, 'keep_all_lights', False)}"
            )

            # Where rejected frames would go (only used when keep_all_lights == False)
            rejected_dir = lights_dir / "rejected"
            if not getattr(self.config, "keep_all_lights", False):
                rejected_dir.mkdir(exist_ok=True)

            # --- Detection phase (same regardless of policy) ---
            for fits_file in fits_files:
                name = fits_file.name

                # 1) Filename-based rejection (e.g. *_failed_*)
                if "_failed_" in name.lower():
                    failed_frames.append(name)
                    self.logger.warning(
                        f"Filename-marked failed frame detected: {name}"
                    )
                    continue

                # 2) Black-frame rejection by mean level
                try:
                    with fits.open(fits_file) as hdul:
                        data = hdul[0].data
                        if data is not None:
                            mean_val = float(np.mean(data))
                            if mean_val < self.config.black_frame_threshold:
                                black_frames.append(name)
                                self.logger.warning(
                                    f"Black frame detected: {name} "
                                    f"(mean={mean_val:.2f} < threshold={self.config.black_frame_threshold})"
                                )
                except Exception as e:
                    self.logger.error(f"Error reading {fits_file}: {e}")

            # --- Policy phase: move vs keep ---
            if getattr(self.config, "keep_all_lights", False):
                # Log only, do not touch any files
                self.logger.info(
                    "Use-all-lights mode ENABLED: no frames will be moved or deleted."
                )
                self.logger.info(
                    f"Detected {len(failed_frames)} filename-failed and "
                    f"{len(black_frames)} black frames; all will still be used for stacking."
                )
            else:
                total_moved = 0

                # Move filename-failed frames
                for frame in failed_frames:
                    src = lights_dir / frame
                    dst = rejected_dir / frame
                    try:
                        if src.exists():
                            shutil.move(str(src), str(dst))
                            total_moved += 1
                            self.logger.info(
                                f"Moved filename-failed frame to rejected/: {frame}"
                            )
                    except Exception as e:
                        self.logger.error(
                            f"Failed to move {frame} to rejected/: {str(e)}"
                        )

                # Move black frames
                for frame in black_frames:
                    src = lights_dir / frame
                    dst = rejected_dir / frame
                    try:
                        if src.exists():
                            shutil.move(str(src), str(dst))
                            total_moved += 1
                            self.logger.info(
                                f"Moved black frame to rejected/: {frame}"
                            )
                    except Exception as e:
                        self.logger.error(
                            f"Failed to move {frame} to rejected/: {str(e)}"
                        )

                remaining = list(lights_dir.glob("*.fit*"))
                self.logger.info(
                    f"Total frames moved to rejected/: {total_moved}. "
                    f"Frames remaining in lights/: {len(remaining)}"
                )

            return True

        except Exception as e:
            self.logger.error(f"Black frame / failed-frame detection failed: {str(e)}")
            return False

    def _stage_registration(self):
        """Stage 3: Register background-extracted sequence bkg_pp_lights"""
        self._update_progress("Image Registration")

        process_dir = Path(self.config.working_dir) / "process"
        #-norot: Disables rotation fitting (assumes equatorial mount with no field rotation)
        commands = [
            f'cd "{process_dir}"',
            "register bkg_pp_lights -kernel=square -minpairs=6 -maxstars=1000 -norot",  
            "close",
        ]

        if not self._run_siril_commands(commands, "Image registration of bkg_pp_lights"):
            self.logger.error("Registration failed")
            return False

        self.logger.info("Registration of bkg_pp_lights completed successfully")
        return True
    
    def _stage_apply_registration(self):
        """
        Stage 3.5: Apply registration transforms to bkg_pp_lights sequence
        to create r_bkg_pp_lights_* with full field-of-view (Naztronomy-style).
        """
        self._update_progress("Applying Registration Transforms")

        process_dir = Path(self.config.working_dir) / "process"

        # Build seqapplyreg command
        cmd_parts = [
            "seqapplyreg bkg_pp_lights",  # Changed from pp_lights
            "-kernel=square",
            "-framing=max",
        ]

        # Optional drizzle
        if getattr(self.config, "use_drizzle", False):
            drizzle_scale = getattr(self.config, "drizzle_factor", 1.5)
            pixfrac = getattr(self.config, "pixfrac", 0.9)
            cmd_parts.extend([
                "-drizzle",
                f"-scale={drizzle_scale}",
                f"-pixfrac={pixfrac}",
            ])
            self.logger.info(
                f"Applying registration with drizzle: "
                f"scale={drizzle_scale}, pixfrac={pixfrac}"
            )
        else:
            self.logger.info("Applying registration without drizzle")

        seqapplyreg_cmd = " ".join(cmd_parts)

        commands = [
            f'cd "{process_dir}"',
            seqapplyreg_cmd,
            "close",
        ]

        if not self._run_siril_commands(commands, "Apply registration transforms (seqapplyreg)"):
            self.logger.error("seqapplyreg failed")
            return False

        # Sanity check: ensure r_bkg_pp_lights_* files were created
        r_files = list(process_dir.glob("r_bkg_pp_lights_*.fit*"))  # Changed from r_pp_lights
        if not r_files:
            self.logger.error(
                f"No r_bkg_pp_lights_*.fit* files found in {process_dir} after seqapplyreg"
            )
            return False

        self.logger.info(
            f"Registration transforms applied successfully: "
            f"{len(r_files)} frames in r_bkg_pp_lights"
        )
        return True
        
    def _stage_stacking(self):
        """Stage 4: Stack registered background-extracted images (r_bkg_pp_lights)"""
        self._update_progress("Image Stacking")

        process_dir = Path(self.config.working_dir) / "process"

        # Stack r_bkg_pp_lights (background-extracted, registered)
        #Use Winsorized Rejection + FWHM Weighting
        #rej w: Winsorized σ-clipping is more robust to satellites/planes in Bortle 8/9
        #-weight=wfwhm: Downweights frames with poor seeing (high FWHM) → sharper stack
        stack_cmd = (
            "stack r_bkg_pp_lights rej w 3 3 "  # Changed from r_pp_lights
            "-weight=wfwhm "
            "-norm=addscale -output_norm "
            "-rgb_equal -maximize -filter-included "
            "-out=stacked_light"
        )

        commands = [
            f'cd "{process_dir}"',
            stack_cmd,
            "close",
        ]

        if not self._run_siril_commands(
            commands,
            "Image stacking r_bkg_pp_lights -> stacked_light"
        ):
            self.logger.error("Stacking failed")
            return False

        # Find stacked_light.fit or stacked_light.fits
        stacked_fits = self._find_existing_fits(process_dir, "stacked_light")
        if stacked_fits is None:
            self.logger.error(
                f"Stacked FITS not created: expected stacked_light.fit or "
                f"stacked_light.fits in {process_dir}"
            )
            return False

        # Copy to working_dir root for inspection
        root_stacked = Path(self.config.working_dir) / f"stacked{stacked_fits.suffix}"
        shutil.copy2(stacked_fits, root_stacked)
        self.logger.info(f"Stacking complete: {stacked_fits}")
        self.logger.info(f"Copied to: {root_stacked}")

        return True

    def _stage_background_extraction(self):
        """Stage 5: Per-frame background extraction with seqsubsky (Bortle 8/9 optimized)."""
        self._update_progress("Background Extraction (seqsubsky per-frame)")

        process_dir = Path(self.config.working_dir) / "process"

        # Verify pp_lights sequence exists
        pp_files = list(process_dir.glob("pp_lights_*.fit*"))
        if not pp_files:
            self.logger.error(
                f"No pp_lights_*.fit* files found in {process_dir} for background extraction"
            )
            return False

        self.logger.info(
            f"Running per-frame background extraction on {len(pp_files)} pp_lights frames"
        )

        # seqsubsky: polynomial order 1 (Bortle 8/9 optimized)
        # Syntax: seqsubsky <sequence> <polynomial_degree>
        commands = [
            f'cd "{process_dir}"',
            "seqsubsky pp_lights 1",  # ✅ FIXED: removed invalid "20" parameter
            "close",
        ]

        if not self._run_siril_commands(commands, "Per-frame background extraction (seqsubsky)"):
            self.logger.error("seqsubsky failed")
            return False

        # Verify bkg_pp_lights_* files were created
        bkg_files = list(process_dir.glob("bkg_pp_lights_*.fit*"))
        if not bkg_files:
            self.logger.error(
                f"No bkg_pp_lights_*.fit* files created in {process_dir} after seqsubsky"
            )
            return False

        self.logger.info(
            f"Per-frame background extraction completed: {len(bkg_files)} frames in bkg_pp_lights"
        )
        return True
    
    def _stage_plate_solve_bkg(self):
        """
        Stage 4: Plate solve the background-extracted sequence (bkg_pp_lights).
        This runs AFTER background extraction, matching Naztronomy's workflow.
        """
        self._update_progress("Plate Solve (bkg_pp_lights)")

        work_dir = Path(self.config.working_dir)
        process_dir = work_dir / "process"

        # Verify bkg_pp_lights sequence exists
        bkg_files = list(process_dir.glob("bkg_pp_lights_*.fit*"))
        if not bkg_files:
            self.logger.error(
                f"No bkg_pp_lights_*.fit* files found in {process_dir} for plate solving"
            )
            return False

        self.logger.info(
            f"Plate solving {len(bkg_files)} bkg_pp_lights frames"
        )

        # Plate solve bkg_pp_lights
        commands = [
            f'cd "{process_dir}"',
            "seqplatesolve bkg_pp_lights -nocache -force",
            "close",
        ]

        success = self._run_siril_commands(
            commands, "Plate solve bkg_pp_lights"
        )

        if not success:
            self.logger.warning(
                "Siril reported an error during plate solving; inspecting outputs..."
            )

        # Check for WCS files
        wcs_files = list(process_dir.glob("bkg_pp_lights_*.wcs"))
        self.logger.info(
            f"Plate solve created {len(wcs_files)} WCS files for bkg_pp_lights"
        )
        
        if not wcs_files:
            self.logger.warning(
                "No WCS files created for bkg_pp_lights; plate solving may have failed"
            )
            # Don't return False - continue anyway like Naztronomy does

        self.logger.info("Plate solve of bkg_pp_lights completed")
        return True
    
    def _stage_color_calibration(self):
        """Stage 6: Color calibration on stacked_light in process/ with Naztronomy-style GAIA detection."""
        self._update_progress("Color Calibration")

        wd = Path(self.config.working_dir)
        process_dir = wd / "process"

        # Input: stacked_light.fit from process/ (background extraction now runs per-frame)
        input_file = self._find_existing_fits(process_dir, "stacked_light")
        if input_file is None:
            self.logger.error(
                f"Input file not found: expected stacked_light.fit/.fits in {process_dir}"
            )
            self.logger.error(
                "Stacking must complete successfully before color calibration"
            )
            return False

        self.logger.info(
            f"Input for color calibration (from process/): {input_file} "
            f"({input_file.stat().st_size} bytes)"
        )

        # --- Detect mono vs RGB by array shape ---
        is_mono = True
        try:
            with fits.open(input_file) as hdul:
                data = hdul[0].data
                if data is not None and data.ndim == 3:
                    if data.shape[0] in (3, 4) or data.shape[-1] in (3, 4):
                        is_mono = False
        except Exception as e:
            self.logger.warning(
                f"Could not inspect FITS structure for mono/color detection: {e}. "
                f"Assuming monochrome and skipping SPCC/PCC."
            )
            is_mono = True

        # === MONO PATH ===
        if is_mono:
            self.logger.info(
                "Stacked file is monochrome (single-layer). "
                "Siril SPCC/PCC commands are not applicable. "
                "Skipping color calibration and copying file to 'stacked_calibrated'."
            )

            proc_out = process_dir / f"stacked_calibrated{input_file.suffix}"
            try:
                shutil.copy2(input_file, proc_out)
                self.logger.info(
                    f"Copied mono stacked file to process/: {proc_out} "
                    f"({proc_out.stat().st_size} bytes)"
                )
            except Exception as e:
                self.logger.error(f"Failed to copy file in process/: {e}")
                return False

            root_out = wd / proc_out.name
            try:
                shutil.copy2(proc_out, root_out)
                self.logger.info(
                    f"Copied mono stacked file to working dir root: {root_out} "
                    f"({root_out.stat().st_size} bytes)"
                )
            except Exception as e:
                self.logger.error(f"Failed to copy file to working dir root: {e}")
                return False

            self.logger.info("Color calibration (bypassed for mono) completed")
            return True

        # === RGB PATH (SPCC/PCC) ===

        # Check for local GAIA catalog availability (Naztronomy-style)
        gaia_available = self._check_gaia_availability()

        # Build SPCC and PCC command lists
        spcc_commands = None
        pcc_commands = [
            f'cd "{process_dir}"',
            "load stacked_light",
            "pcc -limitmag=18.0 -catalog=gaia",
            "save stacked_calibrated",
            "close",
        ]

        if self.config.use_spcc:
            # Naztronomy-style SPCC for Seestar S50:
            # Map GUI filter selection to SPCC oscfilter database names
            filter_type = (self.config.filter_type or "").strip()

            # Exact mapping to Siril SPCC database names
            if "Broadband" in filter_type or "UV/IR" in filter_type:
                oscfilter_value = "UV/IR Block"
            elif "ZWO Seestar LP" in filter_type:
                oscfilter_value = "ZWO Seestar LP"
            elif "SvBONY" in filter_type or "SV220" in filter_type:
                # SvBONY SV220 is a 7nm narrowband filter (Ha/OIII/SII)
                # Use generic narrowband filter profile
                oscfilter_value = "No filter"  # Let SPCC use sensor-only calibration
                self.logger.info(
                    "SvBONY SV220 7nm filter selected: using sensor-only SPCC calibration "
                    "(no matching filter profile in SPCC database)"
                )
            elif "Custom" in filter_type:
                oscfilter_value = "No filter"
                self.logger.info("Custom filter selected: using sensor-only SPCC calibration")
            else:
                # Default fallback
                oscfilter_value = "UV/IR Block"
                self.logger.warning(
                    f"Unknown filter type '{filter_type}'; defaulting to UV/IR Block"
                )

            # SPCC catalog handling (different from PCC)
            # SPCC automatically uses local GAIA if available in Siril's config
            # We don't need to specify catalog parameter for SPCC
            if gaia_available:
                self.logger.info("Local GAIA available: SPCC will use local catalog automatically")
                spcc_line = (
                    'spcc '
                    f'"-oscsensor=ZWO Seestar S50" '
                    f'"-oscfilter={oscfilter_value}" '
                    '"-whiteref=Average Spiral Galaxy"'
                )
            else:
                self.logger.warning(
                    "Local GAIA not available; SPCC will use online GAIA (slower, may fail). "
                    "To download: Siril → Preferences → Astrometry → Download GAIA catalog"
                )
                spcc_line = (
                    'spcc '
                    f'"-oscsensor=ZWO Seestar S50" '
                    f'"-oscfilter={oscfilter_value}" '
                    '"-whiteref=Average Spiral Galaxy"'
                )
            #spcc "-oscsensor=ZWO Seestar S50" "-catalog=localgaia" "-whiteref=Average Spiral Galaxy" "-oscfilter=UV/IR Block"

            
            spcc_commands = [
                f'cd "{process_dir}"',
                "load stacked_light",
                spcc_line,
                "save stacked_calibrated",
                "close",
            ]
            self.logger.info(f"SPCC command: {spcc_line}")
        else:
            self.logger.info("use_spcc=False: will run PCC only.")

        # Execute SPCC/PCC with fallback logic
        if spcc_commands is not None:
            if not self._run_siril_commands(spcc_commands, "Color calibration (SPCC)"):
                self.logger.warning(
                    "SPCC failed (e.g. no stars or SPCC DB issue); falling back to PCC."
                )
                if not self._run_siril_commands(pcc_commands, "Color calibration (PCC fallback)"):
                    self.logger.error(
                        "Both SPCC and PCC failed; no color-calibrated FITS created."
                    )
        else:
            if not self._run_siril_commands(pcc_commands, "Color calibration (PCC)"):
                self.logger.error("PCC failed; no color-calibrated FITS created.")

        # Locate calibrated output and copy to working dir root
        proc_out = self._find_existing_fits(process_dir, "stacked_calibrated")
        if proc_out is not None:
            self.logger.info(
                f"Color-calibrated FITS in process/: {proc_out} "
                f"({proc_out.stat().st_size} bytes)"
            )
            root_out = wd / proc_out.name
            try:
                shutil.copy2(proc_out, root_out)
                self.logger.info(
                    f"Copied color-calibrated FITS to working dir root: {root_out} "
                    f"({root_out.stat().st_size} bytes)"
                )
            except Exception as e:
                self.logger.error(f"Failed to copy calibrated FITS to working dir root: {e}")
                return False
        else:
            self.logger.warning(
                "Color-calibrated FITS not found in process/; subsequent stages may fail"
            )

        self.logger.info("Color calibration completed")
        return True


    def _check_gaia_availability(self) -> bool:
        """Check if local GAIA catalog is available."""
        try:
            if not self.config.gaia_catalog_path:
                self.logger.warning("GAIA catalog path not configured")
                return False
            
            gaia_dir = Path(self.config.gaia_catalog_path)
            
            if gaia_dir.exists() and gaia_dir.is_dir():
                dat_files = list(gaia_dir.glob("*.dat"))
                if dat_files:
                    self.logger.info(
                        f"Local GAIA catalog found: {gaia_dir} "
                        f"({len(dat_files)} HEALPix files)"
                    )
                    return True
            
            self.logger.warning(
                f"GAIA catalog not found at: {gaia_dir}. "
                "To download: Siril → Preferences → Astrometry → Download GAIA catalog"
            )
            return False
            
        except Exception as e:
            self.logger.warning(f"Could not check for local GAIA catalog: {e}")
            return False
    
    def _stage_star_removal(self):
        """Stage 7: Remove stars with StarNet2++ and create stars layer via Siril PixelMath (CLI-safe)."""
        # NEW: Check if StarNet is enabled
        if not getattr(self.config, "use_starnet", False):
            self.logger.info("StarNet disabled (recommended for nebulae); skipping star removal")
        
        # Copy stacked_calibrated to starless and create empty stars layer
        wd = Path(self.config.working_dir)
        input_fits = self._find_existing_fits(wd, "stacked_calibrated")
        
        if input_fits:
            # Copy to starless.fit
            # Copy to starless.fit
            starless_fits = wd / "starless.fit"
            shutil.copy2(input_fits, starless_fits)
            self.logger.info(f"Copied stacked_calibrated to starless.fit (no star removal)")

            # Create empty stars layer (all zeros) matching starless dimensions
            try:
                with fits.open(starless_fits) as hdul:
                    data = hdul[0].data
                    stars_data = np.zeros_like(data)
                    stars_hdu = fits.PrimaryHDU(stars_data, header=hdul[0].header.copy())
                    stars_fits = wd / "stars.fit"
                    stars_hdu.writeto(stars_fits, overwrite=True)
                    
                    # Log dimensions for verification
                    self.logger.info(
                        f"Created empty stars.fit layer: shape={stars_data.shape}, "
                        f"matching starless.fit dimensions"
                    )
            except Exception as e:
                self.logger.error(f"Failed to create empty stars layer: {e}")
                return False
        
        return True
        
        self._update_progress("Star Removal (StarNet2++ + PixelMath stars)")

        wd = Path(self.config.working_dir)

        # 1) Find calibrated stack in working dir (created by _stage_color_calibration)
        input_fits = self._find_existing_fits(wd, "stacked_calibrated")
        if input_fits is None:
            self.logger.error(
                f"Input file not found: expected stacked_calibrated.fit/.fits in {wd}"
            )
            self.logger.error(
                "Color calibration must complete successfully before star removal"
            )
            return False

        if not validate_file_exists(input_fits, self.logger):
            self.logger.error(f"Calibrated stack invalid or unreadable: {input_fits}")
            return False

        self.logger.info(
            f"Input for StarNet: {input_fits} ({input_fits.stat().st_size} bytes)"
        )

        # 2) Convert to 16‑bit TIFF for StarNet (via Siril)
        input_tiff_basename = "stacked_calibrated_for_starnet"
        input_tiff = wd / f"{input_tiff_basename}.tif"

        commands = [
            f'cd "{wd}"',
            "load stacked_calibrated",             # loads stacked_calibrated.fit/.fits
            f"savetif {input_tiff_basename}",      # creates stacked_calibrated_for_starnet.tif
            "close",
        ]

        if not self._run_siril_commands(commands, "Convert to TIFF for StarNet"):
            self.logger.error("Failed to convert stacked_calibrated to TIFF for StarNet")
            return False

        if not input_tiff.exists():
            self.logger.error(f"StarNet input TIFF not created: {input_tiff}")
            return False

        # 3) Run StarNet2++ CLI -> starless.tif
        output_starless_tiff = wd / "starless.tif"

        starnet_cmd = [
            self.config.starnet_path,
            str(input_tiff),
            str(output_starless_tiff),
        ]

        # Optional STRIDE: only if explicitly set
        if self.config.starnet_stride is not None:
            starnet_cmd.append(str(int(self.config.starnet_stride)))

        starnet_dir = str(Path(self.config.starnet_path).parent)

        self.logger.info(
            f"Running StarNet2++: {' '.join(str(c) for c in starnet_cmd)} "
            f"(cwd={starnet_dir})"
        )
        success, _ = run_command(
            starnet_cmd,
            self.logger,
            timeout=900,
            cwd=starnet_dir,
        )
        if not success:
            self.logger.error("StarNet2++ failed")
            return False

        if not output_starless_tiff.exists():
            self.logger.error(f"StarNet2++ output starless TIFF not created: {output_starless_tiff}")
            return False

        self.logger.info(f"StarNet2++ starless output created: {output_starless_tiff}")

        # 4) Read dimensions from FITS headers (unambiguous: NAXIS1=width, NAXIS2=height)
        try:
            # Target geometry (stacked_calibrated)
            with fits.open(input_fits) as hdul:
                hdr = hdul[0].header
                tgt_nx = hdr.get("NAXIS1")  # width
                tgt_ny = hdr.get("NAXIS2")  # height
                if tgt_nx is None or tgt_ny is None:
                    self.logger.error(
                        f"stacked_calibrated FITS header missing NAXIS1/NAXIS2: {input_fits}"
                    )
                    return False

            self.logger.info(
                f"stacked_calibrated geometry: width={tgt_nx}, height={tgt_ny}"
            )

            # Convert starless.tif to starless.fit first, then read its dimensions
            # (We do this in Siril script below, but for scale calculation we need it now)
            # Workaround: run a quick Siril script to convert and read back
            temp_commands = [
                f'cd "{wd}"',
                "load starless",   # loads starless.tif
                "save starless",   # writes starless.fit
                "close",
            ]
            if not self._run_siril_commands(temp_commands, "Convert starless.tif to starless.fit"):
                self.logger.error("Failed to convert starless.tif to starless.fit for dimension reading")
                return False

            starless_fits = self._find_existing_fits(wd, "starless")
            if starless_fits is None:
                self.logger.error("starless.fit not created after conversion from starless.tif")
                return False

            with fits.open(starless_fits) as hdul2:
                hdr2 = hdul2[0].header
                src_nx = hdr2.get("NAXIS1")  # width
                src_ny = hdr2.get("NAXIS2")  # height
                if src_nx is None or src_ny is None:
                    self.logger.error(
                        f"starless.fit FITS header missing NAXIS1/NAXIS2: {starless_fits}"
                    )
                    return False

            self.logger.info(
                f"starless.fit geometry: width={src_nx}, height={src_ny}"
            )

            # Compute scale factor: we want starless_resampled to be at least as large as stacked_calibrated
            scale_x = tgt_nx / src_nx
            scale_y = tgt_ny / src_ny
            scale = max(scale_x, scale_y)

            # Clamp to Siril's allowed range [0.2, 5.0]
            if scale < 0.2:
                self.logger.warning(
                    f"Computed resample scale {scale:.3f} < 0.2; clamping to 0.2."
                )
                scale = 0.2
            elif scale > 5.0:
                self.logger.warning(
                    f"Computed resample scale {scale:.3f} > 5.0; clamping to 5.0."
                )
                scale = 5.0

            self.logger.info(
                f"Resample scale: {scale:.6f} (scale_x={scale_x:.3f}, scale_y={scale_y:.3f})"
            )

        except Exception as e:
            self.logger.error(f"Failed to compute resample scale: {e}")
            return False

        # 5) Siril: resample starless by computed scale factor, then PixelMath
        #    Handle edge case: if scale is very close to 1.0, skip resample and just copy
        if abs(scale - 1.0) < 0.01:
            self.logger.info(
                "Resample scale is ~1.0; skipping resample and copying starless.fit to starless_resampled.fit"
            )
            try:
                shutil.copy2(starless_fits, wd / "starless_resampled.fit")
            except Exception as e:
                self.logger.error(f"Failed to copy starless.fit to starless_resampled.fit: {e}")
                return False
        else:
            # Resample via Siril
            commands = [
                f'cd "{wd}"',
                "load starless",
                f"resample {scale:.6f}",
                "save starless_resampled",
                "close",
            ]

            if not self._run_siril_commands(commands, f"Resample starless by factor {scale:.3f}"):
                self.logger.error("Failed to resample starless.fit")
                return False

        # 6) Crop starless_resampled to match stacked_calibrated, then PixelMath
        # Calculate centered crop offset
        try:
            with fits.open(wd / "starless_resampled.fit") as hdul:
                resampled_nx = hdul[0].header.get("NAXIS1")
                resampled_ny = hdul[0].header.get("NAXIS2")
            
            # Center crop: offset = (resampled - target) / 2
            offset_x = (resampled_nx - tgt_nx) // 2
            offset_y = (resampled_ny - tgt_ny) // 2
            
            self.logger.info(
                f"Cropping starless_resampled from {resampled_nx}×{resampled_ny} "
                f"to {tgt_nx}×{tgt_ny} (offset: {offset_x}, {offset_y})"
            )
        except Exception as e:
            self.logger.error(f"Failed to read starless_resampled dimensions: {e}")
            return False

        commands = [
            f'cd "{wd}"',
            "load starless_resampled",
            f"crop {offset_x} {offset_y} {tgt_nx} {tgt_ny}",
            "save starless_resampled",
            "close",
            "load stacked_calibrated",
            "load starless_resampled",
            'pm "$stacked_calibrated$ - $starless_resampled$"',
            "save stars",
            "close",
        ]

        if not self._run_siril_commands(
            commands, "Create stars FITS via PixelMath"
        ):
            self.logger.error("Failed to generate stars FITS via PixelMath")
            return False

        # 7) Verify outputs
        starless_resampled_fits = self._find_existing_fits(wd, "starless_resampled")
        stars_fits = self._find_existing_fits(wd, "stars")

        if starless_resampled_fits is None or stars_fits is None:
            self.logger.error(
                "starless_resampled.fit or stars.fit not created by PixelMath; "
                "check Siril/PixelMath configuration."
            )
            return False

        self.logger.info(
            f"Star removal completed: starless TIFF={output_starless_tiff}, "
            f"starless_resampled FITS={starless_resampled_fits}, "
            f"stars FITS={stars_fits}"
        )

        # 8) For downstream consistency, also copy starless_resampled.fit to starless.fit
        try:
            dest_starless = wd / "starless.fit"
            shutil.copy2(starless_resampled_fits, dest_starless)
            self.logger.info(
                f"Synchronized starless.fit with starless_resampled.fit: {dest_starless}"
            )
        except Exception as e:
            self.logger.warning(
                f"Failed to overwrite starless.fit with starless_resampled.fit: {e}"
            )

        return True
        
    def _stage_pre_stretch(self):
        """Stage 8.5: Pre-stretch before Cosmic Clarity (optional)"""
        if not self.config.stretch_before_cc:
            return
        
        self.logger.info("\n[Stage 8.5/14] Pre-Stretch Before Cosmic Clarity")
        
        #input_fits = self.working_dir / "starless.fit"
        #input_fits = Path(self.config.working_dir) / "starless.fit"
        work_dir = Path(self.config.working_dir) 
        input_fits = work_dir / "starless.fit"
        output_fits = work_dir / "starless_stretched.fit"
        
        self.logger.info(f"Applying GHS stretch before CC: shadowsclip={self.config.ghs_shadows_clip}, stretchamount={self.config.ghs_stretch_amount}")
        
        script = f"""requires 1.2.0
        cd "{self.working_dir}"
        load starless
        autoghs -payne_d {self.config.ghs_stretch_amount} -payne_b {self.config.ghs_shadows_clip}
        save starless_stretched
        close
        """
        self._run_siril_script(script, "Pre-stretch before Cosmic Clarity")
        
        # Replace starless.fit with stretched version
        if output_fits.exists():
            input_fits.unlink()
            output_fits.rename(input_fits)
            self.logger.info("Pre-stretch completed; starless.fit updated")
        
    def _stage_cosmic_clarity(self):
        """Stage 9: Cosmic Clarity denoise + sharpen"""
        if not self.config.cosmic_clarity_enabled:
            self.logger.info("Cosmic Clarity disabled; skipping")
            return
        """Stage 8: Cosmic Clarity processing (denoise + sharpen, optional SuperRes)."""
        self._update_progress("Cosmic Clarity Processing")

        wd = Path(self.config.working_dir)

        # Base TIFF coming out of StarNet / PixelMath stage
        base_starless_tiff = wd / "starless.tif"
        if not base_starless_tiff.exists():
            self.logger.error(f"Input file not found: {base_starless_tiff}")
            self.logger.error("Star removal must complete successfully before Cosmic Clarity")
            return False

        self.logger.info(
            f"Input for Cosmic Clarity: {base_starless_tiff} "
            f"({base_starless_tiff.stat().st_size} bytes)"
        )

        # ------------------------------------------------------------------
        # 1) Prepare Cosmic Clarity root/input/output dirs
        # ------------------------------------------------------------------
        if not self.config.cosmic_clarity_denoise_path:
            self.logger.warning("Cosmic Clarity denoise path not set; skipping CC stage")
            return True

        cc_root = Path(self.config.cosmic_clarity_denoise_path).parent
        cc_input_dir = cc_root / "input"
        cc_output_dir = cc_root / "output"
        cc_input_dir.mkdir(exist_ok=True)
        cc_output_dir.mkdir(exist_ok=True)

        # Start by copying starless.tif into CC input folder
        cc_input_file = cc_input_dir / base_starless_tiff.name  # starless.tif
        try:
            shutil.copy2(base_starless_tiff, cc_input_file)
            self.logger.info(f"Copied {base_starless_tiff} -> {cc_input_file} for Cosmic Clarity")
        except Exception as e:
            self.logger.error(f"Failed to copy input to Cosmic Clarity input dir: {e}")
            return False

        # Track the "current best" CC output TIFF
        current_cc_tiff: Path = cc_input_file

        # ------------------------------------------------------------------
        # 2) Denoise: matches your tested CLI usage
        #    setiastrocosmicclarity_denoise.exe --denoise_mode full --denoise_strength X
        # ------------------------------------------------------------------
        if self.config.cosmic_clarity_denoise_path:
            denoise_cmd = [
                self.config.cosmic_clarity_denoise_path,
                "--denoise_mode", "full",
                "--denoise_strength", str(self.config.cosmic_clarity_denoise_strength),
            ]
            # Honor GPU setting: CC uses --disable_gpu to force CPU
            if not self.config.use_gpu:
                denoise_cmd.append("--disable_gpu")

            self.logger.info(
                "Running Cosmic Clarity Denoise: "
                + " ".join(str(c) for c in denoise_cmd)
                + f" (cwd={cc_root})"
            )

            success, _ = run_command(
                denoise_cmd,
                self.logger,
                timeout=190000,
                cwd=str(cc_root),
            )
            if not success:
                self.logger.warning(
                    "Cosmic Clarity denoise failed; leaving starless.tif unchanged in pipeline"
                )
            else:
                denoised_tiff = cc_output_dir / "starless_denoised.tif"
                if denoised_tiff.exists():
                    self.logger.info(f"Found denoised output: {denoised_tiff}")
                    current_cc_tiff = denoised_tiff
                    # Overwrite input/starless.tif so sharpen operates on denoised result
                    try:
                        shutil.copy2(denoised_tiff, cc_input_file)
                        self.logger.info(
                            f"Updated CC input TIFF for sharpening: {denoised_tiff} -> {cc_input_file}"
                        )
                    except Exception as e:
                        self.logger.warning(
                            f"Failed to copy denoised TIFF back to input/: {e}. "
                            f"Sharpen (if run) may still use the original."
                        )
                else:
                    self.logger.warning(
                        f"Denoised output not found at expected path: {denoised_tiff}. "
                        f"Continuing with pre-denoise TIFF."
                    )

        # ------------------------------------------------------------------
        # 3) Sharpen: operates on input/starless.tif, writes output/starless_sharpened.tif
        #    Example tested by you:
        #    setiastrocosmicclarity.exe --sharpening_mode Both --nonstellar_strength 0.5
        #                               --stellar_amount 0.5 --auto_detect_psf
        # ------------------------------------------------------------------
        sharpened_tiff = None
        if self.config.cosmic_clarity_sharpen_path:
            # Use separate stellar/nonstellar amounts if available, else fall back to sharpen_amount
            stellar_amt = getattr(self.config, "cosmic_clarity_stellar_amount", self.config.cosmic_clarity_sharpen_amount)
            nonstellar_amt = getattr(self.config, "cosmic_clarity_nonstellar_amount", self.config.cosmic_clarity_sharpen_amount)

            sharpen_cmd = [
                self.config.cosmic_clarity_sharpen_path,
                "--sharpening_mode", "Both",
                "--stellar_amount", str(stellar_amt),
                "--nonstellar_amount", str(nonstellar_amt),
                "--auto_detect_psf",
            ]
            if not self.config.use_gpu:
                sharpen_cmd.append("--disable_gpu")

            self.logger.info(
                "Running Cosmic Clarity Sharpen: "
                + " ".join(str(c) for c in sharpen_cmd)
                + f" (cwd={cc_root})"
            )

            success, _ = run_command(
                sharpen_cmd,
                self.logger,
                timeout=450000,
                cwd=str(cc_root),
            )
            if not success:
                self.logger.warning("Cosmic Clarity sharpen failed; keeping last denoised/original result")
            else:
                sharpened_tiff = cc_output_dir / "starless_sharpened.tif"
                if sharpened_tiff.exists():
                    self.logger.info(f"Found sharpened output: {sharpened_tiff}")
                    current_cc_tiff = sharpened_tiff
                else:
                    self.logger.warning(
                        f"Sharpened output not found at expected path: {sharpened_tiff}. "
                        f"Continuing with previous CC TIFF."
                    )

        # ------------------------------------------------------------------
        # 4) Optional SuperRes: side output only (do not alter main scale)
        # ------------------------------------------------------------------
        if self.config.use_superres and self.config.cosmic_clarity_superres_path:
            if sharpened_tiff is not None and sharpened_tiff.exists():
                superres_cmd = [
                    self.config.cosmic_clarity_superres_path,
                    "--input", str(sharpened_tiff),
                    "--output_dir", str(wd),
                    "--scale", "2",  # 2x upscale as in your manual test
                    "--model_dir", str(cc_root),
                ]
                self.logger.info(
                    "Running Cosmic Clarity SuperRes: "
                    + " ".join(str(c) for c in superres_cmd)
                )
                success, _ = run_command(
                    superres_cmd,
                    self.logger,
                    timeout=180000,
                    cwd=str(wd),  # cwd doesn't matter; we use absolute paths
                )
                if not success:
                    self.logger.warning("Cosmic Clarity SuperRes failed; continuing without superres output")
                else:
                    self.logger.info(
                        "SuperRes completed. Check working dir for "
                        "starless_sharpened_upscaled2x.fit or similar."
                    )
            else:
                self.logger.info(
                    "use_superres=True but sharpened output not available; "
                    "skipping SuperRes to avoid ambiguous input."
                )

        # ------------------------------------------------------------------
        # 5) Copy final CC TIFF back to working_dir/starless.tif
        # ------------------------------------------------------------------
        if current_cc_tiff.exists():
            try:
                shutil.copy2(current_cc_tiff, base_starless_tiff)
                self.logger.info(
                    f"Updated working-dir starless.tif from Cosmic Clarity result: {current_cc_tiff}"
                )
            except Exception as e:
                self.logger.warning(
                    f"Failed to copy Cosmic Clarity TIFF back to working dir: {e}. "
                    f"Continuing with pre-CC starless.tif."
                )
        else:
            self.logger.warning(
                f"Current CC TIFF {current_cc_tiff} does not exist; "
                f"leaving working-dir starless.tif unchanged."
            )

        # ------------------------------------------------------------------
        # 6) Resync starless.fit from the (possibly) updated starless.tif
        # ------------------------------------------------------------------
        self.logger.info("Updating starless FITS from Cosmic Clarity-processed TIFF")

        # Delete existing starless.fit before saving (Siril doesn't support -overwrite)
        starless_fit = wd / "starless.fit"
        if starless_fit.exists():
            try:
                starless_fit.unlink()
                self.logger.info(f"Deleted existing {starless_fit} before resaving")
            except Exception as e:
                self.logger.warning(f"Could not delete {starless_fit}: {e}")

        commands = [
            f'cd "{wd}"',
            "load starless",    # loads starless.tif
            "save starless",    # writes starless.fit
            "close",
        ]

        if not self._run_siril_commands(
            commands, "Update starless FITS after Cosmic Clarity"
        ):
            self.logger.warning(
                "Failed to update starless FITS from Cosmic Clarity result; "
                "continuing with previous starless.fit"
            )
            return True

        starless_fits = self._find_existing_fits(wd, "starless")
        if starless_fits is not None:
            self.logger.info(
                f"Cosmic Clarity-processed starless FITS: "
                f"{starless_fits} ({starless_fits.stat().st_size} bytes)"
            )

        self.logger.info("Cosmic Clarity processing (denoise + sharpen) completed")
        return True

    def _stage_sync_stars_dimensions(self):
        """
        Stage 8.5: Ensure stars.fit matches starless.fit dimensions after Cosmic Clarity.
        This handles cases where Cosmic Clarity changes image dimensions.
        """
        wd = Path(self.config.working_dir)
        
        starless_file = wd / "starless.fit"
        stars_file = wd / "stars.fit"
        
        if not starless_file.exists() or not stars_file.exists():
            self.logger.warning("starless.fit or stars.fit not found; skipping dimension sync")
            return True
        
        # Read dimensions and data first, then close files before writing
        try:
            with fits.open(starless_file) as hdul1:
                starless_shape = hdul1[0].data.shape
                target_data = hdul1[0].data.copy()  # Make a copy
                target_header = hdul1[0].header.copy()
            
            with fits.open(stars_file) as hdul2:
                stars_shape = hdul2[0].data.shape
                old_stars_data = hdul2[0].data.copy()  # Make a copy
            
            # Now both files are closed
            
            if starless_shape == stars_shape:
                self.logger.info(
                    f"Dimensions already match: {starless_shape}. No sync needed."
                )
                return True
            
            self.logger.warning(
                f"Dimension mismatch detected: starless={starless_shape}, stars={stars_shape}"
            )
            self.logger.info("Resizing stars.fit to match starless.fit dimensions...")
            
            # Create new stars array with matching dimensions (all zeros)
            new_stars_data = np.zeros_like(target_data)
            
            # Handle different dimension orders (C, H, W) vs (H, W, C)
            if len(starless_shape) == 3 and len(stars_shape) == 3:
                # Both are 3D - copy overlapping region
                min_c = min(starless_shape[0], stars_shape[0])
                min_h = min(starless_shape[1], stars_shape[1])
                min_w = min(starless_shape[2], stars_shape[2])
                
                new_stars_data[:min_c, :min_h, :min_w] = old_stars_data[:min_c, :min_h, :min_w]
                
                self.logger.info(
                    f"Copied overlapping region: {min_c}×{min_h}×{min_w} from old stars.fit"
                )
            
            # Backup original (files are now closed, so this should work)
            stars_file_backup = wd / "stars_original.fit"
            shutil.copy2(stars_file, stars_file_backup)
            self.logger.info(f"Backed up original stars.fit to {stars_file_backup}")
            
            # Save resized stars.fit (overwrite now that file is closed)
            stars_hdu = fits.PrimaryHDU(new_stars_data, header=target_header)
            stars_hdu.writeto(stars_file, overwrite=True)                
            self.logger.info(
                f"Resized stars.fit to match starless.fit: {starless_shape}"
            )
                
            return True
                
        except Exception as e:
            self.logger.error(f"Failed to sync stars.fit dimensions: {e}")
            return False
        
    def _stage_graxpert_pass2(self):
        """Stage 9: Optional GraXpert Pass 2 on starless (low smoothing for residual gradients)."""
        if not self.config.graxpert_dual_pass:
            self.logger.info("GraXpert Pass 2 disabled; skipping")
            return True

        self._update_progress("Background Extraction (GraXpert Pass 2)")

        wd = Path(self.config.working_dir)
        starless_fits = self._find_existing_fits(wd, "starless")
        if starless_fits is None:
            self.logger.warning("starless.fit not found; skipping GraXpert Pass 2")
            return True

        # Use LOW smoothing (0.0-0.2) for Pass 2 to preserve nebula structure
        pass2_smoothing = min(0.2, self.config.graxpert_smoothing)
        
        output_basename = wd / "starless_graxpert2"

        graxpert_cmd = [
            self.config.graxpert_path,
            "-cli",
            "-cmd", "background-extraction",
            "-output", str(output_basename),
            str(starless_fits),
            "-gpu", "true" if self.config.use_gpu else "false",
            "-ai_version", "1.0.1",
            "-smoothing", str(pass2_smoothing),
        ]

        if hasattr(self.config, "graxpert_correction_mode"):
            mode = self.config.graxpert_correction_mode
            if mode.lower() in ["subtraction", "division"]:
                graxpert_cmd.extend(["-correction", mode.capitalize()])

        self.logger.info(f"Running GraXpert Pass 2 (smoothing={pass2_smoothing})")
        success, _ = run_command(graxpert_cmd, self.logger, timeout=900)
        
        if not success:
            self.logger.warning("GraXpert Pass 2 failed; continuing with Pass 1 result")
            return True

        # Find output and replace starless.fit
        output_fits = self._find_existing_fits(wd, "starless_graxpert2")
        if output_fits:
            shutil.copy2(output_fits, starless_fits)
            self.logger.info(f"Replaced starless.fit with GraXpert Pass 2 result")

        return True

    
    def _stage_recombine_stars(self):
        """Stage 10: Recombine stars with processed nebula using PixelMath."""
        self._update_progress("Recombining Stars")

        wd = Path(self.config.working_dir)

        starless_file = wd / "starless.fit"
        stars_file = wd / "stars.fit"

        missing_files = []
        if not starless_file.exists():
            missing_files.append(f"starless.fit ({starless_file})")
        if not stars_file.exists():
            missing_files.append(f"stars.fit ({stars_file})")

        if missing_files:
            self.logger.error("Missing required input files:")
            for missing in missing_files:
                self.logger.error(f"  - {missing}")
            return False

        self.logger.info(f"Starless file verified: {starless_file}")
        self.logger.info(f"Stars file verified: {stars_file}")

        # Verify dimensions match before PixelMath
        try:
            with fits.open(starless_file) as hdul1, fits.open(stars_file) as hdul2:
                starless_shape = hdul1[0].data.shape
                stars_shape = hdul2[0].data.shape
                
                if starless_shape != stars_shape:
                    self.logger.error(
                        f"Dimension mismatch: starless={starless_shape}, stars={stars_shape}"
                    )
                    self.logger.error(
                        "This indicates a bug in star removal stage. "
                        "Cannot proceed with recombination."
                    )
                    return False
                
                self.logger.info(
                    f"Dimension check passed: both images are {starless_shape}"
                )
        except Exception as e:
            self.logger.error(f"Failed to verify dimensions: {e}")
            return False

        # PixelMath recombination: final = starless + stars
        commands = [
            f'cd "{wd}"',
            'pm "$starless$ + $stars$"',
            "save final_combined",
            "close",
        ]

        if not self._run_siril_commands(commands, "Recombine stars via PixelMath"):
            self.logger.warning("Star recombination failed")
            return False

        final_fits = self._find_existing_fits(wd, "final_combined")
        if final_fits and hasattr(self, "output_dir"):
            output_copy = Path(self.output_dir) / final_fits.name
            shutil.copy2(final_fits, output_copy)
            self.logger.info(f"Final combined output copied to: {output_copy}")

        self.logger.info("Star recombination completed")
        return True
    
    
    
    def _stage_final_stretch(self):
        """Stage 11: Final stretch"""
        if self.config.stretch_before_cc:
            self.logger.info("Stretch already applied before CC; skipping final stretch")
            # Just copy final_combined to final_stretched
            shutil.copy2(
                self.working_dir / "final_combined.fit",
                self.working_dir / "final_stretched.fit"
            )
            return
        """
        Stage 11: Apply final stretch to combined image using AutoGHS.
        AutoGHS automatically calculates optimal stretch parameters based on image histogram.
        """
        wd = Path(self.config.working_dir)
        
        input_file = wd / "final_combined.fit"
        if not input_file.exists():
            self.logger.error(f"Input file not found: {input_file}")
            return False
        
        self.logger.info(f"Input for final stretch: {input_file} ({input_file.stat().st_size} bytes)")
        
        # Apply AutoGHS stretch
        # -linked: apply same stretch to all RGB channels (preserves color balance)
        #Use GUI parameters for GHS stretch
        # shadowsclip = GHS b (symmetry point, typically 0.0-0.5)
        # stretchamount = GHS D (stretch intensity, typically 10-30 for nebulae)
        shadowsclip = self.config.stretch_bp  # Your GUI "Stretch Symmetry (GHS b)"
        stretchamount = self.config.stretch_highlights  # Your GUI "Stretch Intensity (GHS D)"
    
        autoghs_cmd = f"autoghs -linked {shadowsclip} {stretchamount}"
    
        self.logger.info(f"Applying GHS stretch: shadowsclip={shadowsclip}, stretchamount={stretchamount}")
        
        
        commands = [
            f'cd "{wd}"',
            "load final_combined",
            autoghs_cmd,
            "save final_stretched",
            "close",
        ]
        
        #success = self._run_siril_script(commands, "Final stretch")
        success = self._run_siril_commands(commands, "Final stretch")
        if not success:
            self.logger.error("Final stretch failed")
            return False
        
        stretched_file = wd / "final_stretched.fit"
        if not stretched_file.exists():
            self.logger.error(f"Stretched output not found: {stretched_file}")
            return False
        
        self.logger.info(f"Stretched output: {stretched_file} ({stretched_file.stat().st_size} bytes)")
        
        # Copy to outputs directory
        output_dir = self._get_output_dir()
        output_file = output_dir / "final_stretched.fit"
        shutil.copy2(stretched_file, output_file)
        self.logger.info(f"Final stretched output copied to: {output_file}")
        
        self.logger.info("Final stretch completed")
        return True

    def _stage_quality_analysis(self):
        """Stage 12: Quality analysis"""
        self._update_progress("Quality Analysis")

        try:
            final_file = os.path.join(self.config.working_dir, "final_stretched.fit")

            with fits.open(final_file) as hdul:
                data = hdul[0].data

                mean_val = np.mean(data)
                std_val = np.std(data)
                median_val = np.median(data)

                self.logger.info("="*60)
                self.logger.info("Quality Analysis Metrics:")
                self.logger.info(f"  Mean Value: {mean_val:.4f}")
                self.logger.info(f"  Std Dev: {std_val:.4f}")
                self.logger.info(f"  Median: {median_val:.4f}")
                self.logger.info(f"  SNR Estimate: {mean_val/std_val:.2f}")
                self.logger.info("="*60)

            return True

        except Exception as e:
            self.logger.warning(f"Quality analysis failed: {str(e)}")
            return True  # Non-critical failure


# ================================================================
# GUI APPLICATION
# ================================================================

class AstroProcessingGUI:
    """GUI application for astrophotography processing"""

    def __init__(self, root):
        self.root = root
        #self.root.title("SeeStar S50 Astrophotography Processor v4.1.3")
        self.root.title("SeeStar S50 Astrophotography Processor v4.1.5 (Bortle 8/9 Optimized)")
        self.root.geometry("1000x900")

        # Make the GUI scrollable
        self.canvas = tk.Canvas(root)
        self.scrollbar = tk.Scrollbar(root, orient="vertical", command=self.canvas.yview)
        self.scrollable_frame = tk.Frame(self.canvas)

        self.scrollable_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )

        self.canvas.create_window((0, 0), window=self.scrollable_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        # Enable mouse wheel scrolling
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

        self.config = Config()
        self.create_widgets()
        
    def refresh_gaia_status(self):
        """Refresh GAIA catalog availability status."""
        gaia_available = self.check_gaia_for_gui()
        
        if gaia_available:
            status_text = "Local GAIA Catalog Available"
            status_color = "green"
        else:
            status_text = "Local GAIA Catalog Not Available"
            status_color = "red"
        
        self.gaia_status_label.config(text=status_text, fg=status_color)
        
        messagebox.showinfo(
            "GAIA Status",
            f"Local GAIA Catalog: {'Available' if gaia_available else 'Not Available'}\n\n"
            + ("SPCC will use local catalog (fast)" if gaia_available else 
               "SPCC will use online GAIA (slower)\n\nTo download:\nSiril → Preferences → Astrometry → Download GAIA catalog")
        )
        
    def check_gaia_for_gui(self):
        """Check GAIA availability for GUI display."""
        try:
            gaia_path = self.gaia_path_var.get()
            if not gaia_path:
                return False
            
            gaia_dir = Path(gaia_path)
            if gaia_dir.exists() and gaia_dir.is_dir():
                dat_files = list(gaia_dir.glob("*.dat"))
                return len(dat_files) > 0
            
            return False
            
        except Exception as e:
            print(f"GAIA check failed: {e}")
            return False

    def _on_mousewheel(self, event):
        """Handle mouse wheel scrolling"""
        self.canvas.yview_scroll(int(-1*(event.delta/120)), "units")

    def create_widgets(self):
        """Create all GUI widgets"""

        # Title
        title_label = tk.Label(
            self.scrollable_frame,
            text="SeeStar S50 Astrophotography Processor V4.1.5",
            font=("Arial", 16, "bold")
        )
        title_label.grid(row=0, column=0, columnspan=3, pady=10)

        subtitle_label = tk.Label(
            self.scrollable_frame,
            #text="Complete Version - All Features + Windows Compatible",
            text="Bortle 8/9 Optimized - Per-Frame Background Extraction",
            font=("Arial", 10, "italic"),
            fg="blue"
        )
        subtitle_label.grid(row=1, column=0, columnspan=3, pady=5)

        row = 2

        # =========================
        # Basic Settings Section
        # =========================
        settings_frame = tk.LabelFrame(self.scrollable_frame, text="Basic Settings", padx=10, pady=10)
        settings_frame.grid(row=row, column=0, columnspan=3, padx=10, pady=5, sticky="ew")
        row += 1

        # Target Name
        tk.Label(settings_frame, text="Target Name:").grid(row=0, column=0, sticky="w", pady=5)
        self.target_name_var = tk.StringVar(value=self.config.target_name)
        tk.Entry(settings_frame, textvariable=self.target_name_var, width=40).grid(row=0, column=1, pady=5)

        # Working Directory
        tk.Label(settings_frame, text="Working Directory:").grid(row=1, column=0, sticky="w", pady=5)
        self.working_dir_var = tk.StringVar(value=self.config.working_dir)
        tk.Entry(settings_frame, textvariable=self.working_dir_var, width=40).grid(row=1, column=1, pady=5)
        tk.Button(settings_frame, text="Browse", command=self.browse_working_dir).grid(row=1, column=2, padx=5)

        # Filter Type (for SPCC oscfilter mapping)
        tk.Label(settings_frame, text="Filter Type:").grid(row=2, column=0, sticky="w", pady=5)
        self.filter_type_var = tk.StringVar(value=self.config.filter_type)
        filter_dropdown = tk.OptionMenu(
            settings_frame, 
            self.filter_type_var,
            "Broadband (S50 built-in UV/IR)",
            "ZWO Seestar LP",
            "SvBONY SV220 7nm (Ha/OIII/SII)",
            "Custom"
        )
        filter_dropdown.grid(row=2, column=1, sticky="w", pady=5)

        # Target Type (Preset)
        tk.Label(settings_frame, text="Target Type:").grid(row=3, column=0, sticky="w", pady=5)
        self.target_type_var = tk.StringVar(value=self.config.target_type)
        target_dropdown = tk.OptionMenu(
            settings_frame,
            self.target_type_var,
            "Galaxy", "Nebula", "Planetary", "Cluster", "Custom",
            command=self.apply_target_preset
        )
        target_dropdown.grid(row=3, column=1, sticky="w", pady=5)

        # =========================
        # Tool Paths Section
        # =========================
        tools_frame = tk.LabelFrame(self.scrollable_frame, text="Tool Paths", padx=10, pady=10)
        tools_frame.grid(row=row, column=0, columnspan=3, padx=10, pady=5, sticky="ew")
        row += 1

        # Siril CLI Path
        tk.Label(tools_frame, text="Siril CLI:").grid(row=0, column=0, sticky="w", pady=5)
        self.siril_path_var = tk.StringVar(value=self.config.siril_path)
        tk.Entry(tools_frame, textvariable=self.siril_path_var, width=40).grid(row=0, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_file(self.siril_path_var, "Siril CLI")
        ).grid(row=0, column=2, padx=5)

        # GraXpert Path
        tk.Label(tools_frame, text="GraXpert:").grid(row=1, column=0, sticky="w", pady=5)
        self.graxpert_path_var = tk.StringVar(value=self.config.graxpert_path)
        tk.Entry(tools_frame, textvariable=self.graxpert_path_var, width=40).grid(row=1, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_file(self.graxpert_path_var, "GraXpert")
        ).grid(row=1, column=2, padx=5)

        # StarNet2++ Path
        tk.Label(tools_frame, text="StarNet2++:").grid(row=2, column=0, sticky="w", pady=5)
        self.starnet_path_var = tk.StringVar(value=self.config.starnet_path)
        tk.Entry(tools_frame, textvariable=self.starnet_path_var, width=40).grid(row=2, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_file(self.starnet_path_var, "StarNet2++")
        ).grid(row=2, column=2, padx=5)
        # GAIA Catalog Path
        tk.Label(tools_frame, text="GAIA Catalog:").grid(row=7, column=0, sticky="w", pady=5)
        self.gaia_path_var = tk.StringVar(value=self.config.gaia_catalog_path)
        tk.Entry(tools_frame, textvariable=self.gaia_path_var, width=40).grid(row=7, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_directory(self.gaia_path_var, "GAIA Catalog Directory")
        ).grid(row=7, column=2, padx=5)

        # Cosmic Clarity Denoise Path
        tk.Label(tools_frame, text="CC Denoise:").grid(row=3, column=0, sticky="w", pady=5)
        self.cc_denoise_path_var = tk.StringVar(value=self.config.cosmic_clarity_denoise_path)
        tk.Entry(tools_frame, textvariable=self.cc_denoise_path_var, width=40).grid(row=3, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_file(self.cc_denoise_path_var, "CC Denoise")
        ).grid(row=3, column=2, padx=5)

        # Cosmic Clarity Sharpen Path
        tk.Label(tools_frame, text="CC Sharpen:").grid(row=4, column=0, sticky="w", pady=5)
        self.cc_sharpen_path_var = tk.StringVar(value=self.config.cosmic_clarity_sharpen_path)
        tk.Entry(tools_frame, textvariable=self.cc_sharpen_path_var, width=40).grid(row=4, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_file(self.cc_sharpen_path_var, "CC Sharpen")
        ).grid(row=4, column=2, padx=5)

        # StarNet Weights Path
        tk.Label(tools_frame, text="StarNet Weights:").grid(row=5, column=0, sticky="w", pady=5)
        self.starnet_weights_var = tk.StringVar(value=self.config.starnet_weights)
        tk.Entry(tools_frame, textvariable=self.starnet_weights_var, width=40).grid(row=5, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_file(self.starnet_weights_var, "StarNet Weights")
        ).grid(row=5, column=2, padx=5)

        # Cosmic Clarity SuperRes Path
        tk.Label(tools_frame, text="CC SuperRes:").grid(row=6, column=0, sticky="w", pady=5)
        self.cc_superres_path_var = tk.StringVar(value=self.config.cosmic_clarity_superres_path)
        tk.Entry(tools_frame, textvariable=self.cc_superres_path_var, width=40).grid(row=6, column=1, pady=5)
        tk.Button(
            tools_frame,
            text="Browse",
            command=lambda: self.browse_file(self.cc_superres_path_var, "CC SuperRes")
        ).grid(row=6, column=2, padx=5)

        # ====
        # Processing Options
        # ====
        options_frame = tk.LabelFrame(self.scrollable_frame, text="Processing Options", padx=10, pady=10)
        options_frame.grid(row=row, column=0, columnspan=3, padx=10, pady=5, sticky="ew")
        row += 1
        # ====
        # GAIA Catalog Status (after Processing Options section)
        # ====
        gaia_frame = tk.LabelFrame(self.scrollable_frame, text="GAIA Catalog Status", padx=10, pady=10)
        gaia_frame.grid(row=row, column=0, columnspan=3, padx=10, pady=5, sticky="ew")
        row += 1

        # Check GAIA availability
        gaia_available = self.check_gaia_for_gui()

        if gaia_available:
            status_text = "✓ Local GAIA Catalog Available"
            status_color = "green"
            help_text = "SPCC will use local GAIA catalog (fast)"
        else:
            status_text = "✗ Local GAIA Catalog Not Available"
            status_color = "red"
            help_text = "SPCC will use online GAIA (slower, may fail)\nTo download: Siril → Preferences → Astrometry → Download GAIA catalog"

        self.gaia_status_label = tk.Label(
            gaia_frame,
            text=status_text,
            font=("Arial", 10, "bold"),
            fg=status_color
        )
        self.gaia_status_label.grid(row=0, column=0, sticky="w", pady=5)

        tk.Label(
            gaia_frame,
            text=help_text,
            font=("Arial", 9),
            fg="gray",
            justify="left"
        ).grid(row=1, column=0, sticky="w", pady=5)

        # Add refresh button
        tk.Button(
            gaia_frame,
            text="Refresh Status",
            command=self.refresh_gaia_status,
            width=15
        ).grid(row=0, column=1, padx=10, pady=5)

        self.use_gpu_var = tk.BooleanVar(value=self.config.use_gpu)
        tk.Checkbutton(options_frame, text="Use GPU", variable=self.use_gpu_var).grid(
            row=0, column=0, sticky="w", pady=5
        )

        self.use_spcc_var = tk.BooleanVar(value=self.config.use_spcc)
        tk.Checkbutton(options_frame, text="Use SPCC", variable=self.use_spcc_var).grid(
            row=0, column=1, sticky="w", pady=5
        )
        
        gaia_status_frame = tk.Frame(options_frame)
        gaia_status_frame.grid(row=0, column=2, sticky="w", pady=5, padx=10)

        # Check for GAIA catalog directory (not single file)
        gaia_dir = Path("C:/Users/kiran/AppData/Local/siril/siril_cat1_healpix8_xpsamp")
        gaia_available = gaia_dir.exists() and gaia_dir.is_dir() and any(gaia_dir.glob("*.dat"))

        if gaia_available:
            tk.Label(
                gaia_status_frame, 
                text="✓ Local GAIA Available", 
                fg="green", 
                font=("Arial", 9, "bold")
            ).pack()
        else:
            tk.Label(
                gaia_status_frame, 
                text="✗ Local GAIA Not Available", 
                fg="red", 
                font=("Arial", 9, "bold")
            ).pack()

        # NEW: StarNet checkbox (default OFF for nebulae)
        self.use_starnet_var = tk.BooleanVar(value=getattr(self.config, "use_starnet", False))
        tk.Checkbutton(
            options_frame, 
            text="Use StarNet (for galaxies only)", 
            variable=self.use_starnet_var
        ).grid(row=1, column=0, sticky="w", pady=5)

        # UPDATED: GraXpert Pass 2 with better label
        self.graxpert_dual_pass_var = tk.BooleanVar(value=self.config.graxpert_dual_pass)
        tk.Checkbutton(
            options_frame, 
            text="GraXpert Pass 2 (residual gradients)", 
            variable=self.graxpert_dual_pass_var
        ).grid(row=1, column=1, sticky="w", pady=5)

        self.use_superres_var = tk.BooleanVar(value=self.config.use_superres)
        tk.Checkbutton(options_frame, text="Use SuperRes", variable=self.use_superres_var).grid(
            row=2, column=0, sticky="w", pady=5
        )

        self.use_drizzle_var = tk.BooleanVar(value=self.config.use_drizzle)
        tk.Checkbutton(options_frame, text="Use Drizzle", variable=self.use_drizzle_var).grid(
            row=2, column=1, sticky="w", pady=5
        )

        self.cleanup_previous_var = tk.BooleanVar(
            value=getattr(self.config, "cleanup_files", False)
        )
        tk.Checkbutton(
            options_frame,
            text="Clean up previous runs",
            variable=self.cleanup_previous_var
        ).grid(row=3, column=0, sticky="w", pady=5)

        self.keep_unsolved_var = tk.BooleanVar(
            value=getattr(self.config, "keep_unsolved_frames", False)
        )
        tk.Checkbutton(
            options_frame,
            text="Keep unsolved platesolve frames (expert)",
            variable=self.keep_unsolved_var
        ).grid(row=3, column=1, sticky="w", pady=5)

        self.keep_all_lights_var = tk.BooleanVar(value=self.config.keep_all_lights)
        tk.Checkbutton(
            options_frame,
            text="Use all lights (no LP/black-frame rejection)",
            variable=self.keep_all_lights_var
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=5)

        # =========================
        # Processing Parameters
        # =========================
        params_frame = tk.LabelFrame(self.scrollable_frame, text="Processing Parameters", padx=10, pady=10)
        params_frame.grid(row=row, column=0, columnspan=3, padx=10, pady=5, sticky="ew")
        row += 1

        # GraXpert Smoothing (Pass 2 only, clamped to 0.0-0.2)
        tk.Label(
            params_frame, 
            text="GraXpert Pass 2 Smoothing (≤0.2).Only used when checkbox is enabled. Per-frame background extraction (seqsubsky) uses a fixed polynomial order (1) and doesn't use this smoothing parameter"
        ).grid(row=0, column=0, sticky="w", pady=5)
        self.graxpert_smoothing_var = tk.DoubleVar(value=min(0.2, self.config.graxpert_smoothing))
        graxpert_slider = tk.Scale(
            params_frame, from_=0.0, to=0.2, resolution=0.01,  # Changed max from 1.0 to 0.2
            orient=tk.HORIZONTAL, variable=self.graxpert_smoothing_var, length=200
        )
        graxpert_slider.grid(row=0, column=1, pady=5)

        # GraXpert Correction Mode
        tk.Label(params_frame, text="GraXpert Correction:").grid(row=1, column=0, sticky="w", pady=5)
        self.graxpert_correction_mode_var = tk.StringVar(
            value=getattr(self.config, "graxpert_correction_mode", "Subtraction")
        )
        tk.OptionMenu(
            params_frame,
            self.graxpert_correction_mode_var,
            "Subtraction",
            "Division"
        ).grid(row=1, column=1, sticky="w", pady=5)

        # Denoise Strength (Bortle 8/9 default: 0.4)
        tk.Label(params_frame, text="Denoise Strength:").grid(row=2, column=0, sticky="w", pady=5)
        self.denoise_strength_var = tk.DoubleVar(value=self.config.cosmic_clarity_denoise_strength)
        denoise_slider = tk.Scale(
            params_frame, from_=0.0, to=1.0, resolution=0.1,
            orient=tk.HORIZONTAL, variable=self.denoise_strength_var, length=200
        )
        denoise_slider.grid(row=2, column=1, pady=5)
        # Cosmic Clarity Enable/Disable (add BEFORE denoise slider at row 2)
        self.cosmic_clarity_enabled_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            params_frame,
            text="Enable Cosmic Clarity Processing",
            variable=self.cosmic_clarity_enabled_var
        ).grid(row=2, column=2, sticky="w", pady=5, padx=10)

        # Sharpen Amount (Bortle 8/9 default: 0.5)
        # Stellar Sharpening (Bortle 8/9 default: 0.4)
        tk.Label(params_frame, text="Sharpen Stellar:").grid(row=3, column=0, sticky="w", pady=5)
        self.stellar_sharpen_var = tk.DoubleVar(
            value=getattr(self.config, "cosmic_clarity_stellar_amount", 0.4)
        )
        stellar_slider = tk.Scale(
            params_frame, from_=0.0, to=1.0, resolution=0.1,
            orient=tk.HORIZONTAL, variable=self.stellar_sharpen_var, length=200
        )
        stellar_slider.grid(row=3, column=1, pady=5)

        # Nonstellar Sharpening (Bortle 8/9 default: 0.4)
        tk.Label(params_frame, text="Sharpen Nonstellar:").grid(row=4, column=0, sticky="w", pady=5)
        self.nonstellar_sharpen_var = tk.DoubleVar(
            value=getattr(self.config, "cosmic_clarity_nonstellar_amount", 0.4)
        )
        nonstellar_slider = tk.Scale(
            params_frame, from_=0.0, to=1.0, resolution=0.1,
            orient=tk.HORIZONTAL, variable=self.nonstellar_sharpen_var, length=200
        )
        nonstellar_slider.grid(row=4, column=1, pady=5)

        # Stretch Black Point (GHS b parameter: symmetry point)
        tk.Label(params_frame, text="Stretch Symmetry (GHS b):").grid(row=5, column=0, sticky="w", pady=5)
        self.stretch_bp_var = tk.DoubleVar(value=self.config.stretch_bp)
        stretch_bp_slider = tk.Scale(
            params_frame, from_=0.0, to=0.5, resolution=0.01,
            orient=tk.HORIZONTAL, variable=self.stretch_bp_var, length=200
        )
        stretch_bp_slider.grid(row=5, column=1, pady=5)

        # Stretch Highlights (GHS D parameter: 10-30 for nebulae)    
        tk.Label(params_frame, text="Stretch Intensity (GHS D):").grid(row=6, column=0, sticky="w", pady=5)
        self.stretch_highlights_var = tk.DoubleVar(value=self.config.stretch_highlights)
        stretch_hl_slider = tk.Scale(
            params_frame, from_=10.0, to=30.0, resolution=1.0,
            orient=tk.HORIZONTAL, variable=self.stretch_highlights_var, length=200
        )
        stretch_hl_slider.grid(row=6, column=1, pady=5)

        # Stretch Before CC checkbox (add after GHS D slider at row 7)
        self.stretch_before_cc_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            params_frame,
            text="Apply stretch BEFORE Cosmic Clarity (experimental)",
            variable=self.stretch_before_cc_var
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=5)
        # =========================
        # Preset Management
        # =========================
        preset_frame = tk.LabelFrame(self.scrollable_frame, text="Preset Management", padx=10, pady=10)
        preset_frame.grid(row=row, column=0, columnspan=3, padx=10, pady=5, sticky="ew")
        row += 1

        tk.Button(preset_frame, text="Save Preset", command=self.save_preset, width=15).grid(
            row=0, column=0, padx=5, pady=5
        )
        tk.Button(preset_frame, text="Load Preset", command=self.load_preset_dialog, width=15).grid(
            row=0, column=1, padx=5, pady=5
        )

        # =========================
        # Action Buttons
        # =========================
        button_frame = tk.Frame(self.scrollable_frame)
        button_frame.grid(row=row, column=0, columnspan=3, pady=20)
        row += 1

        tk.Button(
            button_frame,
            text="Start Processing",
            command=self.start_processing,
            bg="#4CAF50",
            fg="white",
            font=("Arial", 12, "bold"),
            width=20,
            height=2
        ).pack(side="left", padx=10)

        tk.Button(
            button_frame,
            text="Exit",
            command=self.root.quit,
            bg="#f44336",
            fg="white",
            font=("Arial", 12, "bold"),
            width=20,
            height=2
        ).pack(side="left", padx=10)

        # =========================
        # Progress Bar & Status
        # =========================
        self.progress_var = tk.DoubleVar()
        self.progress_bar = ttk.Progressbar(
            self.scrollable_frame,
            variable=self.progress_var,
            maximum=100,
            length=600
        )
        self.progress_bar.grid(row=row, column=0, columnspan=3, pady=10)
        row += 1

        self.status_label = tk.Label(self.scrollable_frame, text="Ready", font=("Arial", 10), fg="green")
        self.status_label.grid(row=row, column=0, columnspan=3, pady=10)

    def browse_directory(self, var, title):
        """Browse for a directory"""
        directory = filedialog.askdirectory(title=f"Select {title}")
        if directory:
            var.set(directory)
        
    def apply_target_preset(self, preset_name):
        """Apply target-specific preset"""
        self.config.apply_preset(preset_name)
        
        # Update GUI sliders
        self.graxpert_smoothing_var.set(self.config.graxpert_smoothing)
        self.denoise_strength_var.set(self.config.cosmic_clarity_denoise_strength)
        self.stellar_sharpen_var.set(getattr(self.config, "cosmic_clarity_stellar_amount", 0.4))
        self.nonstellar_sharpen_var.set(getattr(self.config, "cosmic_clarity_nonstellar_amount", 0.4))
        self.stretch_bp_var.set(self.config.stretch_bp)
        self.stretch_highlights_var.set(self.config.stretch_highlights)
        
        messagebox.showinfo("Preset Applied", f"Applied {preset_name} preset settings")

    def save_preset(self):
        """Save current settings to preset file"""
        filename = filedialog.asksaveasfilename(
            title="Save Preset",
            defaultextension=".json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        
        if filename:
            # Update config from GUI
            self.update_config_from_gui()
            
            if self.config.save_preset(filename):
                messagebox.showinfo("Success", f"Preset saved to {filename}")
            else:
                messagebox.showerror("Error", "Failed to save preset")

    def load_preset_dialog(self):
        """Load settings from preset file"""
        filename = filedialog.askopenfilename(
            title="Load Preset",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        
        if filename:
            if self.config.load_preset(filename):
                # Update GUI from config
                self.update_gui_from_config()
                messagebox.showinfo("Success", f"Preset loaded from {filename}")
            else:
                messagebox.showerror("Error", "Failed to load preset")

    def update_config_from_gui(self):
        """Update config object from GUI values"""
        self.config.target_name = self.target_name_var.get()
        self.config.working_dir = self.working_dir_var.get()
        self.config.filter_type = self.filter_type_var.get()
        self.config.target_type = self.target_type_var.get()
        self.config.siril_path = self.siril_path_var.get()
        self.config.graxpert_path = self.graxpert_path_var.get()
        self.config.use_starnet = self.use_starnet_var.get()
        self.config.starnet_path = self.starnet_path_var.get()
        self.config.starnet_weights = self.starnet_weights_var.get()
        self.config.gaia_catalog_path = self.gaia_path_var.get()
        self.config.cosmic_clarity_denoise_path = self.cc_denoise_path_var.get()
        self.config.cosmic_clarity_sharpen_path = self.cc_sharpen_path_var.get()
        self.config.use_gpu = self.use_gpu_var.get()
        self.config.use_spcc = self.use_spcc_var.get()
        self.config.graxpert_dual_pass = self.graxpert_dual_pass_var.get()
        self.config.graxpert_correction_mode = self.graxpert_correction_mode_var.get()
        self.config.graxpert_smoothing = self.graxpert_smoothing_var.get()
        self.config.use_drizzle = self.use_drizzle_var.get()
        self.config.cosmic_clarity_denoise_strength = self.denoise_strength_var.get()
        self.config.cosmic_clarity_stellar_amount = self.stellar_sharpen_var.get()
        self.config.cosmic_clarity_nonstellar_amount = self.nonstellar_sharpen_var.get()    
        self.config.use_superres = self.use_superres_var.get()
        self.config.cosmic_clarity_superres_path = self.cc_superres_path_var.get()
        self.config.stretch_bp = self.stretch_bp_var.get()
        self.config.stretch_highlights = self.stretch_highlights_var.get()
        self.config.cleanup_files = self.cleanup_previous_var.get()
        self.config.keep_unsolved_frames = self.keep_unsolved_var.get()
        self.config.keep_all_lights = self.keep_all_lights_var.get()
        self.config.cosmic_clarity_enabled = self.cosmic_clarity_enabled_var.get()
        self.config.stretch_before_cc = self.stretch_before_cc_var.get()
             

    def update_gui_from_config(self):
        """Update GUI values from config object"""
        self.cleanup_previous_var.set(getattr(self.config, 'cleanup_files', False))
        self.target_name_var.set(self.config.target_name)
        self.working_dir_var.set(self.config.working_dir)
        self.filter_type_var.set(self.config.filter_type)
        self.target_type_var.set(self.config.target_type)
        self.siril_path_var.set(self.config.siril_path)
        self.graxpert_path_var.set(self.config.graxpert_path)
        self.starnet_path_var.set(self.config.starnet_path)
        self.use_starnet_var.set(getattr(self.config, "use_starnet", False))
        self.cc_denoise_path_var.set(self.config.cosmic_clarity_denoise_path)
        self.cc_sharpen_path_var.set(self.config.cosmic_clarity_sharpen_path)
        self.use_gpu_var.set(self.config.use_gpu)
        self.use_spcc_var.set(self.config.use_spcc)
        self.graxpert_dual_pass_var.set(self.config.graxpert_dual_pass)
        self.use_superres_var.set(self.config.use_superres)
        self.use_drizzle_var.set(self.config.use_drizzle)
        self.graxpert_smoothing_var.set(self.config.graxpert_smoothing)
        self.graxpert_correction_mode_var.set(
            getattr(self.config, "graxpert_correction_mode", "Subtraction")
        )
        self.denoise_strength_var.set(self.config.cosmic_clarity_denoise_strength)
        self.stellar_sharpen_var.set(getattr(self.config, "cosmic_clarity_stellar_amount", 0.4))
        self.nonstellar_sharpen_var.set(getattr(self.config, "cosmic_clarity_nonstellar_amount", 0.4))
        self.stretch_bp_var.set(self.config.stretch_bp)
        self.stretch_highlights_var.set(self.config.stretch_highlights)
        self.starnet_weights_var.set(self.config.starnet_weights)
        self.cc_superres_path_var.set(self.config.cosmic_clarity_superres_path)
        self.keep_unsolved_var.set(getattr(self.config, "keep_unsolved_frames", False))
        self.keep_all_lights_var.set(self.config.keep_all_lights)
        self.cosmic_clarity_enabled_var.set(self.config.cosmic_clarity_enabled)
        self.stretch_before_cc_var.set(self.config.stretch_before_cc)

    def browse_working_dir(self):
        """Browse for working directory"""
        directory = filedialog.askdirectory(title="Select Working Directory")
        if directory:
            self.working_dir_var.set(directory)

    def browse_file(self, var, title):
        """Browse for a file"""
        filename = filedialog.askopenfilename(title=f"Select {title}")
        if filename:
            var.set(filename)

    def update_progress(self, current, total, stage_name):
        """Update progress bar and status"""
        progress_pct = (current / total) * 100
        self.progress_var.set(progress_pct)
        self.status_label.config(text=f"Stage {current}/{total}: {stage_name}", fg="orange")
        self.root.update()

    def start_processing(self):
        """Start the processing pipeline"""
        # Update config from GUI
        self.update_config_from_gui()
        
        # Validate inputs
        if not self.config.target_name:
            messagebox.showerror("Error", "Please enter a target name")
            return

        if not self.config.working_dir or not os.path.exists(self.config.working_dir):
            messagebox.showerror("Error", "Please select a valid working directory")
            return

        # Validate tool paths
        if not self.config.validate_tool_paths():
            return

        # Confirm start
        response = messagebox.askyesno(
            "Confirm Processing",
            f"Start processing '{self.config.target_name}'?\n\n"
            f"Working Directory: {self.config.working_dir}\n"
            f"Target Type: {self.config.target_type}\n"
            f"GPU: {'Enabled' if self.config.use_gpu else 'Disabled'}\n"
            f"SPCC: {'Enabled' if self.config.use_spcc else 'Disabled'}"
        )

        if not response:
            return

        # Reset progress
        self.progress_var.set(0)
        self.status_label.config(text="Processing... Please wait", fg="orange")
        self.root.update()

        # Run processing in a separate thread
        def run_pipeline():
            try:
                pipeline = ProcessingPipeline(self.config, progress_callback=self.update_progress)

                # Clean previous runs + process/ BEFORE creating new output dir
                if self.cleanup_previous_var.get():
                    pipeline.cleanup_previous_runs(delete_process=True)

                # Now create fresh outputs/run_{timestamp} for this run
                pipeline._setup_output_directory()

                success = pipeline.run()

                if success:
                    self.root.after(0, lambda: self.progress_var.set(100))
                    self.root.after(0, lambda: self.status_label.config(
                        text="Processing completed successfully!", fg="green"))
                    self.root.after(0, lambda: messagebox.showinfo(
                        "Success",
                        f"Processing completed!\n\n"
                        f"Output: {os.path.join(self.config.working_dir, self.config.target_name + '_FINAL.tif')}"
                    ))
                else:
                    self.root.after(0, lambda: self.status_label.config(
                        text="Processing failed. Check logs.", fg="red"))
                    self.root.after(0, lambda: messagebox.showerror(
                        "Error",
                        "Processing failed. Check the log file for details."
                    ))
            except Exception as e:
                self.root.after(0, lambda: self.status_label.config(
                    text=f"Error: {str(e)}", fg="red"))
                self.root.after(0, lambda: messagebox.showerror(
                    "Error",
                    f"An error occurred:\n{str(e)}\n\nCheck the log file."
                ))

        thread = threading.Thread(target=run_pipeline, daemon=True)
        thread.start()


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(
        description="SeeStar S50 Astrophotography Processor V4.1.3"
    )
    parser.add_argument(
        "-gui",
        action="store_true",
        help="Launch the GUI (default if no arguments are provided)",
    )
    parser.add_argument(
        "-load_preset",
        type=str,
        help="Path to JSON preset file to load",
    )

    args = parser.parse_args()

    # GUI mode: either explicitly requested, or no headless preset provided
    if args.gui or not args.load_preset:
        root = tk.Tk()
        app = AstroProcessingGUI(root)

        # Optional: pre-load preset into GUI if provided
        if args.load_preset:
            if app.config.load_preset(args.load_preset):
                app.update_gui_from_config()

        root.mainloop()
    else:
        # Headless mode: run pipeline directly from preset
        config = Config()
        if args.load_preset:
            if not config.load_preset(args.load_preset):
                print(f"Failed to load preset from {args.load_preset}")
                sys.exit(1)

        pipeline = ProcessingPipeline(config)

        # Honor cleanup flag from preset if set
        if getattr(config, "cleanup_files", False):
            pipeline.cleanup_previous_runs(delete_process=True)

        pipeline._setup_output_directory()
        success = pipeline.run()
        sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()