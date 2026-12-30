"""
Settings configuration for the Bitwig MCP Server.

This module provides configuration settings using Pydantic for validation.
"""

import logging
from pathlib import Path
from typing import Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """
    Application settings with validation.

    Attributes:
        app_name (str): The application name identifier.
        app_logo_image (Path): The path to the application logo image.
        app_tagline (str): The application tagline/description.
        root_dir (Path): The root directory of the application.
        log_level (str): The logging level (e.g., ERROR, WARN, INFO, DEBUG).
        bitwig_host (str): The hostname or IP address of the Bitwig Studio instance.
        bitwig_send_port (int): The port to send OSC messages to Bitwig.
        bitwig_receive_port (int): The port to receive OSC messages from Bitwig.
        mcp_port (int): The port for the MCP server's HTTP/SSE transport.
    """

    app_name: str = "bitwig-mcp-server"
    app_tagline: str = "MCP server for Bitwig Studio."
    root_dir: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent
    )
    app_logo_image: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent / "logo.jpg"
    )
    log_level: str = Field(default="INFO", description="The logging level.")

    # Bitwig settings
    bitwig_host: str = Field(
        default="127.0.0.1", description="Bitwig Studio host address"
    )
    bitwig_send_port: int = Field(
        default=8000, description="Port to send OSC messages to Bitwig"
    )
    bitwig_receive_port: int = Field(
        default=9000, description="Port to receive OSC messages from Bitwig"
    )
    track_bank_size: int = Field(
        default=40,
        ge=1,
        le=200,
        description=(
            "Track bank page size configured in DrivenByMoss OSC settings. Only used "
            "until Bitwig has reported its tracks, which shows the real size"
        ),
    )

    refresh_timeout: float = Field(
        default=5.0,
        gt=0,
        description=(
            "Seconds to wait for Bitwig to answer a /refresh, and to report tracks "
            "at startup and after opening a new project"
        ),
    )

    confirm_timeout: float = Field(
        default=10.0,
        gt=0,
        description="Seconds to wait for Bitwig to confirm a change",
    )

    arm_confirm_timeout: float = Field(
        default=10.0,
        gt=0,
        description="Seconds a recipe waits for Bitwig to confirm a track is armed",
    )

    project_ready_timeout: float = Field(
        default=30.0,
        gt=0,
        description=(
            "Seconds apply_session waits for a new project's audio engine and tracks"
        ),
    )

    new_project_settle_delay: float = Field(
        default=3.0,
        ge=0,
        description=(
            "Seconds apply_session waits after a new project's audio engine is on, "
            "before it activates anything"
        ),
    )

    new_project_timeout: float = Field(
        default=10.0,
        gt=0,
        description=(
            "Seconds new_project waits for Bitwig to report the new project, and "
            "then its audio engine"
        ),
    )

    # check_levels thresholds, on the 0-127 VU scale
    level_silent_threshold: int = Field(
        default=20,
        description="Peak VU at or below this is SILENT (0-127 scale, provisional)",
    )
    level_hot_threshold: int = Field(
        default=118,
        description="Peak VU at or above this is HOT (0-127 scale, provisional)",
    )

    # DrivenByMoss action slots
    new_project_action_slot: int = Field(
        default=1,
        ge=1,
        le=20,
        description="DrivenByMoss action slot mapped to Bitwig's New project action",
    )
    activate_engine_action_slot: int = Field(
        default=2,
        ge=0,
        le=20,
        description=(
            "DrivenByMoss action slot mapped to Bitwig's Activate Engine for Project "
            "action. 0 if not mapped, to send /project/engine instead"
        ),
    )
    mapped_action_slots: list[int] = Field(
        default_factory=lambda: list(range(1, 18)),
        description=(
            "Action slots that have an action mapped in DrivenByMoss, as a JSON list. "
            "Other slots are refused because they run Undo"
        ),
    )

    # activate_track and deactivate_track
    bitwig_app_name: str = Field(
        default="Bitwig Studio",
        description="macOS application name, used to bring Bitwig to the front",
    )
    bring_to_front_delay: float = Field(
        default=0.5, ge=0, description="Seconds to wait after bringing Bitwig forward"
    )
    show_tracks_delay: float = Field(
        default=0.3, ge=0, description="Seconds to wait after showing hidden tracks"
    )
    select_track_delay: float = Field(
        default=0.3, ge=0, description="Seconds to wait after selecting the track"
    )
    focus_track_header_delay: float = Field(
        default=1.0,
        ge=0,
        description="Seconds to wait after focusing the track header area",
    )

    hide_tracks_delay: float = Field(
        default=0.5, ge=0, description="Seconds to wait before hiding tracks again"
    )

    # Recipes
    recipes_path: Path = Field(
        default=Path("~/.config/bitwig-mcp/recipes.yaml"),
        description="Instrument and session recipes for this machine",
    )

    # MCP settings
    mcp_port: int = Field(
        default=8080, description="Port for MCP server HTTP/SSE transport"
    )

    # Eventide H9 (over MIDI, no Bitwig needed)
    h9_midi_port: str = Field(
        default="Port 5",
        description=(
            "Part of the MIDI port name the H9 is on. The DIN connection through the "
            "MOTU micro lite is port 5 (the port name varies, so match by text)"
        ),
    )
    h9_poll_interval: float = Field(
        default=2.0,
        ge=0,
        description=(
            "Seconds between reads of the H9's current preset while its port is open; "
            "0 turns polling off"
        ),
    )
    h9_write_gap: float = Field(
        default=1.0,
        ge=0,
        description=(
            "Minimum seconds between writes to the H9's sound. A write asked for sooner "
            "waits; closer writes are not all heard"
        ),
    )
    h9_presets_timeout: float = Field(
        default=75.0,
        gt=0,
        description=(
            "Seconds to wait for the H9's preset list. The pedal takes about 40 s to build "
            "it over DIN"
        ),
    )
    h9_presets_path: Path = Field(
        default=Path("~/.config/bitwig-mcp/h9-presets.json"),
        description="Where the H9's preset list is kept between runs",
    )

    class Config:
        """Configuration for settings behavior."""

        env_file = ".env"
        env_file_encoding = "utf-8"
        env_prefix = "BITWIG_MCP_"
        case_sensitive = False

    @field_validator("log_level")
    def validate_log_level(cls, v: str) -> str:
        """Validate the log level is a recognized value.

        Args:
            v: The log level value

        Returns:
            The validated log level

        Raises:
            ValueError: If log level is not valid
        """
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        if v.upper() not in valid_levels:
            raise ValueError(f"log_level must be one of {', '.join(valid_levels)}")
        return v.upper()

    @field_validator("app_name")
    def validate_app_name(cls, v: str) -> str:
        """Validate the app name is not empty.

        Args:
            v: The app name value

        Returns:
            The validated app name

        Raises:
            ValueError: If app name is empty
        """
        if not v.strip():
            raise ValueError("app_name must not be empty")
        return v

    def configure_logging(self) -> None:
        """Configure logging based on settings."""
        log_level = getattr(logging, self.log_level)
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )
        logger.info(f"Logging configured with level {self.log_level}")

    @property
    def env_file_path(self) -> Optional[Path]:
        """Get the path to the loaded .env file.

        Returns:
            Path to the .env file if it exists, None otherwise
        """
        env_file = self.root_dir / self.Config.env_file
        return env_file if env_file.exists() else None


def get_settings() -> Settings:
    """Get application settings from environment.

    Returns:
        Configured Settings instance
    """
    try:
        settings = Settings()
        settings.configure_logging()
        return settings
    except Exception as e:
        logger.error(f"Error loading settings: {e}")
        raise
