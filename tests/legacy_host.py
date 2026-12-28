"""Frozen pre-retirement startup for inherited regression fixtures only."""
from main import AuraBot as Base, settings_refresh, logger, os, commands
import cogs
from pathlib import Path
legacy = str(Path(__file__).parent / "legacy")
if legacy not in cogs.__path__:
    cogs.__path__ = [*cogs.__path__,legacy]

class AuraBot(Base):
    async def setup_hook(self):
        await super().setup_hook()
        if os.getenv("AURA_SWITCHBLADE_QUALIFICATION") == "private":
            try:
                await self.load_extension("cogs.switchblade_qualification")
            except Exception:
                logger.warning("Optional private Switchblade qualification failed to load.")
        if os.getenv("AURA_SWITCHBLADE_COMMUNITY") == "enabled":
            try:
                await self.load_extension("cogs.switchblade_community")
            except Exception:
                logger.warning("Optional community Switchblade lookups failed to load.")
        if os.getenv("AURA_SWITCHBLADE_BRIDGE3") == "isolated":
            from switchblade_host import BridgeBinding, BridgeRuntime
            binding = BridgeBinding.from_env(os.environ)
            if binding is None:
                logger.warning("Isolated Switchblade Bridge/3 binding is incomplete or invalid.")
            else:
                self.switchblade_runtime = BridgeRuntime(binding)
                config_path = os.getenv("AURA_SWITCHBLADE_BRIDGE3_CONFIG")
                if (not config_path and os.getenv("AURA_SWITCHBLADE_BRIDGE3_PRIVATE_CHANNEL")
                        and set(binding.targets) == {"observe"}):
                    try:
                        if os.getenv("HTLL_B1"):
                            try:
                                await self.load_extension("cogs.htll_chat")
                                if os.getenv("HTLL_B2"):
                                    try:
                                        await self.load_extension("cogs.htll_admin")
                                    except Exception:
                                        logger.warning("Optional HTLL administration unavailable.")
                            except Exception:
                                logger.warning("Optional HTLL chat unavailable.")
                        await self.load_extension("cogs.switchblade_census")
                        await self.load_extension("cogs.switchblade_reads")
                    except commands.ExtensionError:
                        logger.warning("Private census held at startup.")
                if config_path:
                    from switchblade_application import IsolatedApplication, IsolatedConfig
                    try:
                        config = IsolatedConfig.read(config_path)
                        self.switchblade_application = IsolatedApplication(self.switchblade_runtime, binding, config, bot=self)
                        if config.private_channel is not None:
                            await self.load_extension("cogs.switchblade_isolated")
                        self._switchblade_start_attempted = False
                        self.add_listener(self.start_isolated_switchblade, "on_ready")
                    except Exception:
                        logger.warning("Optional isolated Switchblade application failed to bind.")
                        application = getattr(self, "switchblade_application", None)
                        if application is not None:
                            await application.close()
                            del self.switchblade_application

    async def start_isolated_switchblade(self):
        if self._switchblade_start_attempted:
            return
        self._switchblade_start_attempted = True
        try:
            await self.switchblade_application.start()
        except (OSError, ValueError, TimeoutError):
            logger.warning("Isolated Switchblade runtime held after discovery failure.")

    async def close(self):
        chat = self.get_cog("Chat")
        if chat is not None:
            await chat.shutdown()
        runtime = getattr(self, "switchblade_runtime", None)
        application = getattr(self, "switchblade_application", None)
        try:
            if application is not None:
                await application.close()
            elif runtime is not None:
                await runtime.close()
        finally:
            await super().close()

