"""🤖 Highrise Bot + Flask Keepalive v3.1 - Correcciones

Cambios principales:
- Dispatch: ahora distingue correctamente entre comandos (empiezan con "/") y nombres de telepoints.
- Carga/guardado de loops implementado.
- Manejo tolerante de respuestas (resp.content o lista directa).
- Flask rutas devuelven JSON con jsonify.
- Robusteces en parsing de comandos y control de tareas.
"""

import os
import json
import time
import logging
import threading
import asyncio
import random
import subprocess
import re
from typing import Any

from flask import Flask, jsonify

# IMPORT DE LA LIBRERÍA HIGHRISE (suponiendo que provee BaseBot, User, Position, AnchorPosition)
from highrise import BaseBot, User, Position, AnchorPosition

logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)

@app.route('/')
def home():
    return "OK", 200

@app.route('/health')
def health():
    return jsonify({"status": "alive", "bot": "running"}), 200

def run_flask():
    try:
        logger.info("Starting Flask keepalive server on 0.0.0.0:8080")
        app.run(host="0.0.0.0", port=8080, debug=False, use_reloader=False)
    except Exception as e:
        logger.error(f"Flask server error: {e}")


class CommandDispatcher:
    """Gestor de comandos con persistencia JSON."""

    # Permisos por rol - HOST tiene acceso a TODO
    ROLE_PERMISSIONS = {
        "vip": [
            "help", "say", "wallet", "list", "suscribete", "subslist",
            "top", "convos", "suscriptores",
            "summon", "follow", "stopfollow", "tele"
        ],
        "moderador": [
            "help", "say", "summon", "follow", "stopfollow",
            "list", "subslist", "top", "compartirubicacion",
            "tele", "convos", "suscriptores"
        ]
    }

    COMMAND_LEVEL_REQUIREMENTS = {
        "help": 0, "say": 0, "wallet": 0, "list": 0, "follow": 0, "stopfollow": 0,
        "bot": 0, "tip": 0, "loop": 0, "stops": 0, "create": 0, "summon": 0, "tele": 0,
        "suscribete": 0, "subslist": 0, "convos": 0, "suscriptores": 0,
        "compartirubicacion": 0, "top": 0, "setrol": 100, "delrol": 100
    }

    def __init__(self, bot, data_dir="data"):
        self.bot = bot
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)

        self.tele_file = os.path.join(self.data_dir, "telepoints.json")
        self.loops_file = os.path.join(self.data_dir, "loops.json")
        self.subs_file = os.path.join(self.data_dir, "subscribers.json")
        self.roles_file = os.path.join(self.data_dir, "roles.json")

        # Cargar persistencia (si no existe, se crean archivos vacíos)
        self.telepoints = self._ensure_load(self.tele_file, {})
        # Cargar loops y convertir keys a int si es posible
        raw_loops = self._ensure_load(self.loops_file, {})
        self.loop_messages = {}
        for k, v in raw_loops.items():
            try:
                ik = int(k)
            except Exception:
                try:
                    ik = int(float(k))
                except Exception:
                    ik = k
            self.loop_messages[ik] = v

        self.loop_tasks = {}
        self.subscribers = self._ensure_load(self.subs_file, {})
        self.roles = self._ensure_load(self.roles_file, {})  # user_id: "vip" | "moderador"
        self.conversations = {}
        self.follow_task = None
        self.follow_running = False
        self.bot_position: Position | AnchorPosition | None = None

        # SISTEMA AFK - En memoria, NO se guarda en archivos
        self.user_activity = {}  # user_id: {"username": str, "last_active": timestamp}
        self.afk_warned = set()  # IDs de usuarios advertidos
        self.blacklist = set()   # IDs de usuarios bloqueados del sistema de props
        self.afk_monitor_task: asyncio.Task | None = None

        # SISTEMA MODERACIÓN - En memoria, NO se guarda
        self.bad_words = ["puta", "mierda", "idiota", "gil", "boludo", "pendejo", "imbecil", "estúpido"]
        self.user_strikes = {}  # user_id: count
        self.muted_users = {}   # user_id: unmute_timestamp
        self.moderation_monitor_task: asyncio.Task | None = None

        self._register_commands()
        logger.info(f"CommandDispatcher initialized with {len(self.commands)} commands")
        logger.info(f"Roles loaded: {len(self.roles)} users with roles")

    def _ensure_load(self, path, default):
        try:
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(default, f, ensure_ascii=False, indent=2)
                return default.copy() if isinstance(default, dict) else default
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Error loading {path}: {e}")
            return default.copy() if isinstance(default, dict) else default

    def _save_json(self, path, data):
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Error saving {path}: {e}")

    def save_telepoints(self):
        self._save_json(self.tele_file, self.telepoints)

    def save_loops(self):
        # Convertir keys a str para JSON
        self._save_json(self.loops_file, {str(k): v for k, v in self.loop_messages.items()})

    def save_subscribers(self):
        self._save_json(self.subs_file, self.subscribers)

    def save_roles(self):
        self._save_json(self.roles_file, self.roles)

    def _register_commands(self):
        self.commands = {
            "help": self.cmd_help,
            "tip": self.cmd_tip,
            "loop": self.cmd_loop,
            "stops": self.cmd_stop_loop,
            "create": self.cmd_create,
            "tele": self.cmd_tele,
            "summon": self.cmd_summon,
            "bot": self.cmd_bot,
            "wallet": self.cmd_wallet,
            "list": self.cmd_list_tele,
            "follow": self.cmd_follow,
            "stopfollow": self.cmd_stop_follow,
            "say": self.cmd_say,
            "suscribete": self.cmd_subscribe,
            "subslist": self.cmd_subs_list,
            "convos": self.cmd_convo_list,
            "suscriptores": self.cmd_subscribers,
            "compartirubicacion": self.cmd_share_location,
            "top": self.cmd_top_subscribers,
            "setrol": self.cmd_set_role,
            "delrol": self.cmd_del_role
        }

    async def dispatch(self, user, message: str):
        """Procesa y ejecuta comandos o telepoints por nombre.

        Ahora: si el mensaje comienza con '/', lo interpreta como comando.
               Si no comienza con '/', se interpreta como nombre de telepoint.
        """
        logger.debug(f"Dispatch called - User: {user.username}, Message: {message}")

        if not message or not message.strip():
            logger.debug("No message to dispatch")
            return

        message = message.strip()

        # Si es comando (empieza con '/'), procesar como comando
        if message.startswith("/"):
            parts = message.lstrip("/").split()
            if not parts:
                return
            command = parts[0].lower()
            args = parts[1:]
            logger.debug(f"Command: {command}, Args: {args}, Registered: {command in self.commands}")

            if command in self.commands:
                has_perm = await self._has_permission(user, command)
                logger.debug(f"Command {command}, user has permission: {has_perm}")

                if not has_perm:
                    await self._chat("🚫 No tenés permiso para este comando.")
                    return

                try:
                    logger.info(f"Executing command: {command} by {user.username}")
                    await self.commands[command](user, args)
                    logger.info(f"Command {command} executed successfully")
                except Exception as e:
                    logger.exception(f"Exception in command {command}: {e}")
                    await self._chat(f"❌ Error: {e}")
            else:
                logger.debug(f"Command not found: {command}")
                await self._chat(f"❓ Comando desconocido: /{command}")
            return

        # Si no es comando, intentar telepoint por nombre (solo host/vip/moderador)
        tele_name = message.lower()
        if tele_name in self.telepoints:
            uid = str(user.id)
            is_host = await self._is_host(user)
            user_role = self.roles.get(uid, None)

            # Permitir solo host, vip y moderador
            if not (is_host or user_role in ["vip", "moderador"]):
                await self._chat("❌ No tenés permiso para usar telepoints por nombre.")
                return

            try:
                tele_data = self.telepoints[tele_name]
                # Manejar tanto caso dict como Position
                if isinstance(tele_data, dict):
                    pos = Position(**tele_data)
                else:
                    # Si por alguna razón se guardó Position serializada, intentar reconstruir
                    pos = Position(x=tele_data.get("x"), y=tele_data.get("y"), z=tele_data.get("z"), facing=tele_data.get("facing", "FrontRight"))
                logger.info(f"Teleporting {user.username} to {tele_name}: {pos}")

                await self.bot.highrise.teleport(str(user.id), pos)
                await self._chat(f"📍 {user.username} movido a {tele_name}")

            except Exception as e:
                logger.error(f"Error teleporting to {tele_name}: {e}")
                await self._chat(f"❌ Error: {e}")
            return

        # Si no es comando ni telepoint conocido, ignorar o informar
        logger.debug(f"Mensaje no reconocido ni telepoint: {message}")

    async def _has_permission(self, user, command: str) -> bool:
        """Validar permiso usando sistema de roles"""
        uid = str(user.id)

        # HOST tiene acceso a TODO
        if await self._is_host(user):
            logger.debug(f"HOST {user.username} has permission for {command}")
            return True

        # Sin rol = acceso limitado solo a comandos públicos
        if uid not in self.roles:
            logger.debug(f"User {user.username} has no role - checking public commands")
            public_commands = ["help", "wallet", "list", "subslist", "top", "convos", "suscriptores"]
            has_perm = command in public_commands
            logger.debug(f"User {user.username} public command {command}: {has_perm}")
            return has_perm

        # Verificar permisos por rol
        user_role = self.roles[uid]
        allowed_commands = self.ROLE_PERMISSIONS.get(user_role, [])
        has_perm = command in allowed_commands

        logger.debug(f"User {user.username} (role: {user_role}) command {command}: {has_perm}")
        return has_perm

    async def _is_host(self, user) -> bool:
        is_host = str(user.id) == str(getattr(self.bot, "owner_id", ""))
        logger.debug(f"User {user.username} is_host: {is_host} (user.id={user.id}, owner_id={getattr(self.bot, 'owner_id', 'NOT SET')})")
        return is_host

    async def _chat(self, msg: str):
        try:
            await self.bot.highrise.chat(msg)
        except Exception as e:
            logger.error(f"Error sending chat: {e}")

    async def _get_user_by_name(self, username: str):
        try:
            users_resp = await self.bot.highrise.get_room_users()
            users_list = getattr(users_resp, "content", users_resp)
            for u_pos in users_list:
                # Puede ser (user, pos) o dicts; soportar ambos
                try:
                    u, pos = u_pos
                except Exception:
                    # si viene como dict
                    u = u_pos
                    pos = None
                if getattr(u, "username", "").lower() == username.lower():
                    return u, pos
        except Exception as e:
            logger.error(f"Error getting user by name: {e}")
        return None, None

    def _amount_to_gold_bar(self, amount_str: str):
        mapping = {
            "1": "gold_bar_1", "5": "gold_bar_5", "10": "gold_bar_10",
            "50": "gold_bar_50", "100": "gold_bar_100", "500": "gold_bar_500",
            "1k": "gold_bar_1k", "1000": "gold_bar_1k",
            "5k": "gold_bar_5000", "5000": "gold_bar_5000",
            "10k": "gold_bar_10k", "10000": "gold_bar_10k"
        }
        return mapping.get(amount_str.lower())

    def _calculate_offset_position(self, host_pos, offset_distance=0.8):
        """Calcula posición detrás del host basada en su orientación facing."""
        try:
            facing = getattr(host_pos, "facing", "FrontRight")
            x = float(getattr(host_pos, "x", 0.0))
            y = float(getattr(host_pos, "y", 0.0))
            z = float(getattr(host_pos, "z", 0.0))
        except Exception:
            facing = "FrontRight"
            x, y, z = 0.0, 0.0, 0.0

        # Calcular offset según la dirección (detrás = -offset en la dirección)
        if facing == "FrontRight":
            x -= offset_distance
            z -= offset_distance
        elif facing == "FrontLeft":
            x += offset_distance
            z -= offset_distance
        elif facing == "BackRight":
            x -= offset_distance
            z += offset_distance
        elif facing == "BackLeft":
            x += offset_distance
            z += offset_distance
        else:
            # fallback: retroceder en z
            z -= offset_distance

        new_pos = Position(x=x, y=y, z=z, facing=facing)
        logger.debug(f"Calculated new position: x={x}, y={y}, z={z}, facing={facing}")
        return new_pos

    async def cmd_help(self, user, args):
        """Listar todos los comandos disponibles según rol (en múltiples mensajes)"""
        is_host = await self._is_host(user)
        uid = str(user.id)
        user_role = self.roles.get(uid, None)

        if is_host:
            await self._chat("🏆 HOST - ACCESO TOTAL:")
            await self._chat("🔐 ROLES: /setrol @user [vip|moderador] | /delrol @user")
            await self._chat("🚶 MOVIMIENTO: /follow | /stopfollow | /summon | /tele [nombre] | /compartirubicacion")
            await self._chat("⚙️ ADMIN: /bot | /create [nombre] | /loop [id] [msg] | /stops [id]")
            await self._chat("💰 ECONOMÍA: /tip [all|al|@user] [cantidad]")
            await self._chat("💬 CHAT: /say [mensaje]")
            await self._chat("📊 INFO: /wallet | /list | /suscribete | /subslist | /top | /convos | /suscriptores | /help")
        elif user_role == "vip":
            await self._chat("⭐ VIP - TUS COMANDOS:")
            await self._chat("💬 /say [mensaje] - Enviar mensaje")
            await self._chat("💰 /wallet - Ver saldo | /suscribete - Suscribirse")
            await self._chat("📊 /list | /subslist | /top | /convos | /suscriptores")
            await self._chat("❌ Bloqueado: /tip, /create, /summon, /bot, /follow, /loop, /tele")
        elif user_role == "moderador":
            await self._chat("🛡 MODERADOR - TUS COMANDOS:")
            await self._chat("🚶 /say | /summon | /follow | /stopfollow | /compartirubicacion | /tele [nombre]")
            await self._chat("📊 /list | /subslist | /top | /convos | /suscriptores")
            await self._chat("❌ Bloqueado: /tip, /create, /bot, /loop")
        else:
            await self._chat("👤 SIN ROL - COMANDOS PÚBLICOS:")
            await self._chat("📊 /help | /wallet | /list | /subslist | /top | /convos | /suscriptores")
            await self._chat("💡 Pide al HOST que te asigne rol: /setrol @tunombre vip")

    async def cmd_tip(self, user, args):
        if len(args) < 2:
            await self._chat("Formato: /tip [all|@user|al] [cantidad]")
            return
        target = args[0].lower()
        amount_str = args[1]
        gold_bar = self._amount_to_gold_bar(amount_str)
        if not gold_bar:
            await self._chat("❌ Cantidad inválida. Use: 1,5,10,50,100,500,1k,5k,10k")
            return
        try:
            users_resp = await self.bot.highrise.get_room_users()
            users_list = getattr(users_resp, "content", users_resp)
        except Exception as e:
            logger.error(f"Error getting room users for tip: {e}")
            await self._chat("❌ Error obteniendo lista de usuarios.")
            return

        if target == "all":
            await self._chat("💰 Enviando propinas a todos...")
            try:
                for u, _ in users_list:
                    uid = str(u.id)
                    if uid != str(user.id) and uid not in self.blacklist:
                        try:
                            await self.bot.highrise.tip_user(uid, gold_bar)
                        except Exception:
                            pass
                    elif uid in self.blacklist:
                        logger.info(f"Blocking tip to {u.username} - AFK")
            except Exception as e:
                logger.error(f"Error en tip all: {e}")
        elif target == "al":
            await self._chat("💰 Enviando propinas a 5 aleatorios...")
            try:
                eligible = [(u, p) for u, p in users_list if str(u.id) != str(user.id) and str(u.id) not in self.blacklist]
                if eligible:
                    for u, _ in random.sample(eligible, min(5, len(eligible))):
                        try:
                            await self.bot.highrise.tip_user(str(u.id), gold_bar)
                        except Exception:
                            pass
            except Exception as e:
                logger.error(f"Error en tip al: {e}")
        elif target.startswith("@"):
            target_name = target.lstrip("@")
            target_user, _ = await self._get_user_by_name(target_name)
            if target_user:
                if str(target_user.id) in self.blacklist:
                    await self._chat(f"🚫 {target_user.username} está bloqueado del sistema de props por inactividad.")
                    logger.info(f"Blocking tip to {target_user.username} - AFK blacklist")
                    return
                try:
                    await self.bot.highrise.tip_user(str(target_user.id), gold_bar)
                    await self._chat(f"💰 Propina de {amount_str} a {target_user.username}")
                except Exception as e:
                    await self._chat(f"❌ Error: {e}")
            else:
                await self._chat("❌ Usuario no encontrado.")
        else:
            await self._chat("Formato inválido. Usa: /tip [all|al|@usuario] [cantidad]")

    async def cmd_loop(self, user, args):
        if not args:
            await self._chat("Formato: /loop [id] [mensaje]")
            return
        # intentar parsear id
        try:
            loop_id = int(args[0])
            message = " ".join(args[1:]).strip()
        except Exception:
            # si no es int, usar id 1 y mensaje completo
            loop_id = 1
            message = " ".join(args).strip()

        if not message:
            await self._chat("Especifica un mensaje.")
            return

        interval = {1: 300, 2: 180}.get(loop_id, 120)

        # Cancel previous if exists
        if loop_id in self.loop_tasks:
            try:
                self.loop_tasks[loop_id].cancel()
            except Exception:
                pass

        self.loop_messages[loop_id] = message
        self.save_loops()

        async def runner(lid, msg, intr):
            try:
                while True:
                    await self._chat(msg)
                    await asyncio.sleep(intr)
            except asyncio.CancelledError:
                logger.info(f"Loop {lid} cancelled")
                return

        task = asyncio.create_task(runner(loop_id, message, interval))
        self.loop_tasks[loop_id] = task
        await self._chat(f"🔄 Loop {loop_id} iniciado cada {interval}s")

    async def cmd_stop_loop(self, user, args):
        if not args:
            for t in list(self.loop_tasks.values()):
                try:
                    t.cancel()
                except Exception:
                    pass
            self.loop_tasks.clear()
            self.loop_messages.clear()
            self.save_loops()
            await self._chat("⏹️ Todos los loops detenidos.")
        else:
            try:
                lid = int(args[0])
                if lid in self.loop_tasks:
                    self.loop_tasks[lid].cancel()
                    del self.loop_tasks[lid]
                if lid in self.loop_messages:
                    del self.loop_messages[lid]
                self.save_loops()
                await self._chat(f"⏹️ Loop {lid} detenido.")
            except Exception:
                await self._chat("Formato: /stops [id]")

    async def cmd_create(self, user, args):
        """Guardar telepoint (x,y,z,facing) basado en la posición del host en sala."""
        if not await self._is_host(user):
            await self._chat("❌ Solo el host puede crear telepoints.")
            logger.warning(f"Non-host {user.username} tried to create telepoint")
            return

        if not args:
            await self._chat("Formato: /create [nombre]")
            return

        name = args[0].lower()
        try:
            users_resp = await self.bot.highrise.get_room_users()
            users_list = getattr(users_resp, "content", users_resp)
            host_found = False
            for u, pos in users_list:
                if str(u.id) == str(getattr(self.bot, "owner_id", "")):
                    self.telepoints[name] = {
                        "x": float(pos.x),
                        "y": float(pos.y),
                        "z": float(pos.z),
                        "facing": getattr(pos, "facing", "FrontRight")
                    }
                    logger.info(f"Saved telepoint '{name}': {self.telepoints[name]}")
                    self.save_telepoints()
                    await self._chat(f"📍 Telepoint '{name}' creado: {self.telepoints[name]}")
                    host_found = True
                    break
            if not host_found:
                await self._chat("❌ Host no encontrado en la sala.")
        except Exception as e:
            logger.error(f"Error en cmd_create: {e}")
            await self._chat(f"❌ Error: {e}")

    async def cmd_tele(self, user, args):
        """Teleport: /tele @user nombre"""
        if not await self._is_host(user):
            await self._chat("❌ Solo el host puede teleportar.")
            logger.warning(f"Non-host {user.username} tried to teleport")
            return

        if len(args) < 2:
            await self._chat("Formato: /tele [@user] [nombre]")
            return

        target_name = args[0].lstrip("@")
        tele_name = args[1].lower()

        if tele_name not in self.telepoints:
            await self._chat(f"❌ Telepoint '{tele_name}' no existe.")
            return

        target_user, _ = await self._get_user_by_name(target_name)
        if target_user:
            try:
                tele_data = self.telepoints[tele_name]
                pos = Position(**tele_data) if isinstance(tele_data, dict) else Position(x=tele_data.x, y=tele_data.y, z=tele_data.z, facing=getattr(tele_data, "facing", "FrontRight"))
                logger.info(f"Teleporting {target_user.username} to {tele_name}: {pos}")

                await self.bot.highrise.teleport(str(target_user.id), pos)
                await self._chat(f"📍 {target_user.username} teleportado a {tele_name}")
            except Exception as e:
                logger.error(f"Error en teleport: {e}")
                await self._chat(f"❌ Error: {e}")
        else:
            await self._chat("❌ Usuario no encontrado.")

    async def cmd_summon(self, user, args):
        """Invocar usuario a la posición del host"""
        if not await self._is_host(user):
            await self._chat("❌ Solo el host puede invocar.")
            logger.warning(f"Non-host {user.username} tried to summon")
            return

        try:
            users_resp = await self.bot.highrise.get_room_users()
            users_list = getattr(users_resp, "content", users_resp)
            host_pos = None
            for u, pos in users_list:
                if str(u.id) == str(getattr(self.bot, "owner_id", "")):
                    host_pos = pos
                    break

            if not host_pos:
                await self._chat("❌ Host no en sala.")
                return

            if args:
                target_name = args[0].lstrip("@")
                target, _ = await self._get_user_by_name(target_name)
                if target:
                    await self.bot.highrise.teleport(str(target.id), host_pos)
                    await self._chat(f"✨ {target.username} invocado.")
                else:
                    await self._chat("❌ Usuario no encontrado.")
            else:
                await self._chat("Formato: /summon [@user]")

        except Exception as e:
            logger.error(f"Error en cmd_summon: {e}")
            await self._chat(f"❌ Error: {e}")

    async def cmd_bot(self, user, args):
        try:
            users_resp = await self.bot.highrise.get_room_users()
            users_list = getattr(users_resp, "content", users_resp)
            for u, pos in users_list:
                if str(u.id) == str(getattr(self.bot, "owner_id", "")):
                    # mover bot a position del host
                    await self.bot.highrise.teleport(str(self.bot.bot_id), pos)
                    await self._chat("🤖 Bot teleportado al host.")
                    return
            await self._chat("❌ Host no encontrado.")
        except Exception as e:
            logger.error(f"Error en cmd_bot: {e}")
            await self._chat(f"❌ Error: {e}")

    async def cmd_wallet(self, user, args):
        """Obtener wallet real del bot - acceder a CurrencyItem en content"""
        try:
            logger.info("Fetching wallet from get_wallet()...")
            response = await self.bot.highrise.get_wallet()
            logger.info(f"Wallet response type: {type(response)}")

            content = getattr(response, "content", response)
            gold_amount = 0
            try:
                for item in content:
                    if getattr(item, "type", "").lower() == 'gold' or item.get("type", "").lower() == "gold":
                        gold_amount = getattr(item, "amount", item.get("amount", 0))
                        break
            except Exception:
                logger.debug("Wallet content parsing fallback")
            await self._chat(f"💰 Bot tiene {gold_amount} gold")
        except Exception as e:
            logger.error(f"Error en cmd_wallet: {e}", exc_info=True)
            await self._chat(f"❌ Error: {e}")

    async def cmd_list_tele(self, user, args):
        if not self.telepoints:
            await self._chat("No hay telepoints. Usa /create")
            return
        msg = "📍 Telepoints:\n" + "\n".join(self.telepoints.keys())
        await self._chat(msg)

    async def cmd_follow(self, user, args):
        """Seguir al host usando walk_to() con offset detrás"""
        if not await self._is_host(user):
            await self._chat("❌ Solo el host puede activar follow.")
            logger.warning(f"Non-host {user.username} tried to enable follow")
            return

        if self.follow_running:
            await self._chat("Ya estoy siguiendo.")
            return

        self.follow_running = True
        await self._chat("👣 Siguiendo al host con walk_to()...")
        logger.info("Follow mode activated")

        async def follow_loop():
            try:
                while self.follow_running:
                    try:
                        users_resp = await self.bot.highrise.get_room_users()
                        users_list = getattr(users_resp, "content", users_resp)
                        for u, pos in users_list:
                            if str(u.id) == str(getattr(self.bot, "owner_id", "")):
                                offset_pos = self._calculate_offset_position(pos, offset_distance=0.8)
                                logger.debug(f"Following host to {offset_pos} (offset from {pos})")
                                await self.bot.highrise.walk_to(offset_pos)
                                break
                    except Exception as e:
                        logger.error(f"Error in follow loop: {e}")

                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                logger.info("Follow loop cancelled")
                return

        self.follow_task = asyncio.create_task(follow_loop())

    async def cmd_stop_follow(self, user, args):
        self.follow_running = False
        if self.follow_task:
            try:
                self.follow_task.cancel()
            except Exception:
                pass
            self.follow_task = None
        await self._chat("⏸️ Dejé de seguir.")
        logger.info("Follow mode deactivated")

    async def cmd_say(self, user, args):
        if args:
            msg = " ".join(args)
            await self._chat(f"🤖 {msg}")
        else:
            await self._chat("❌ /say [mensaje]")

    async def cmd_subscribe(self, user, args):
        uid = str(user.id)
        if uid not in self.subscribers:
            self.subscribers[uid] = {"username": getattr(user, "username", uid), "total_gold": 0, "date": time.time()}
            self.save_subscribers()
            await self._chat(f"✨ ¡{user.username} suscrito!")
        else:
            await self._chat("Ya estás suscrito.")

    async def cmd_subs_list(self, user, args):
        """Listar suscriptores actuales"""
        try:
            if not self.subscribers:
                await self._chat("📋 No hay suscriptores aún. Usa /suscribete para sumarte!")
                return

            subs_list = list(self.subscribers.items())[:10]
            logger.info(f"Showing {len(subs_list)} subscribers")

            msg = "📋 SUSCRIPTORES:\n━━━━━━━━━━━━━━━━━━━━━\n"
            for uid, sub_data in subs_list:
                username = sub_data.get('username', uid)
                gold = sub_data.get('total_gold', 0)
                msg += f"👤 {username}: {gold}g\n"

            msg += "━━━━━━━━━━━━━━━━━━━━━"
            await self._chat(msg)
        except Exception as e:
            logger.error(f"Error en cmd_subs_list: {e}")
            await self._chat(f"❌ Error: {e}")

    async def cmd_convo_list(self, user, args):
        await self._chat(f"💬 Conversaciones registradas: {len(self.conversations)}")

    async def cmd_subscribers(self, user, args):
        await self.cmd_subs_list(user, args)

    async def cmd_share_location(self, user, args):
        """Compartir ubicación actual del usuario"""
        try:
            users_resp = await self.bot.highrise.get_room_users()
            users_list = getattr(users_resp, "content", users_resp)
            for u, pos in users_list:
                if str(u.id) == str(user.id):
                    msg = f"📍 {user.username} está en: X={pos.x:.2f}, Y={pos.y:.2f}, Z={pos.z:.2f} ({pos.facing})"
                    await self._chat(msg)
                    logger.info(f"Location shared: {user.username} at {pos}")
                    return
            await self._chat("❌ No se encontró tu posición.")
        except Exception as e:
            logger.error(f"Error en cmd_share_location: {e}")
            await self._chat(f"❌ Error al compartir ubicación: {e}")

    # ==================== SISTEMA DE ROLES ====================

    async def cmd_set_role(self, user, args):
        """Asignar rol a usuario: /setrol @usuario vip | /setrol @usuario moderador"""
        if not await self._is_host(user):
            await self._chat("🚫 Solo el HOST puede asignar roles.")
            return

        if len(args) < 2:
            await self._chat("Formato: /setrol @usuario [vip|moderador]")
            return

        target_name = args[0].lstrip("@")
        role = args[1].lower()

        if role not in ["vip", "moderador"]:
            await self._chat("❌ Rol inválido. Usa: vip o moderador")
            return

        target_user, _ = await self._get_user_by_name(target_name)
        if not target_user:
            await self._chat(f"❌ Usuario {target_name} no encontrado.")
            return

        uid = str(target_user.id)
        self.roles[uid] = role
        self.save_roles()

        logger.info(f"✅ {target_user.username} ahora es {role.upper()}")
        await self._chat(f"✅ {target_user.username} ahora es {role.upper()}")

    async def cmd_del_role(self, user, args):
        """Quitar rol: /delrol @usuario"""
        if not await self._is_host(user):
            await self._chat("🚫 Solo el HOST puede quitar roles.")
            return

        if len(args) < 1:
            await self._chat("Formato: /delrol @usuario")
            return

        target_name = args[0].lstrip("@")
        target_user, _ = await self._get_user_by_name(target_name)
        if not target_user:
            await self._chat(f"❌ Usuario {target_name} no encontrado.")
            return

        uid = str(target_user.id)
        if uid not in self.roles:
            await self._chat(f"❌ {target_user.username} no tiene rol asignado.")
            return

        del self.roles[uid]
        self.save_roles()

        logger.info(f"🗑 Rol eliminado de {target_user.username}")
        await self._chat(f"🗑 Rol eliminado de {target_user.username}")

    async def cmd_top_subscribers(self, user, args):
        """Mostrar top 5 suscriptores por oro"""
        try:
            if not self.subscribers:
                await self._chat("🏆 No hay suscriptores. ¡Sé el primero con /suscribete!")
                return

            top = sorted(self.subscribers.items(), key=lambda x: x[1].get("total_gold", 0), reverse=True)[:5]
            logger.info(f"Top subscribers: {[s[1].get('username', s[0]) for s in top]}")

            msg = "🏆 TOP 5 SUSCRIPTORES:\n━━━━━━━━━━━━━━━━━━━━━\n"
            for i, (uid, sub_data) in enumerate(top, 1):
                username = sub_data.get('username', uid)
                gold = sub_data.get('total_gold', 0)
                medal = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"][i-1]
                msg += f"{medal} {i}. {username}: {gold}g\n"

            msg += "━━━━━━━━━━━━━━━━━━━━━"
            await self._chat(msg)
        except Exception as e:
            logger.error(f"Error en cmd_top_subscribers: {e}")
            await self._chat(f"❌ Error: {e}")

    # ==================== SISTEMA AFK ====================

    def update_user_activity(self, user: User):
        """Actualizar actividad de usuario y sacarlo de blacklist si está"""
        uid = str(user.id)
        current_time = time.time()

        # Registrar/actualizar actividad
        self.user_activity[uid] = {
            "username": user.username,
            "last_active": current_time
        }

        # Si estaba advertido, sacarlo
        if uid in self.afk_warned:
            self.afk_warned.discard(uid)
            logger.info(f"✅ {user.username} salió de AFK_WARNED")

        # Si estaba en blacklist, sacarlo y notificar (intentar crear task si hay loop)
        if uid in self.blacklist:
            self.blacklist.discard(uid)
            logger.info(f"✅ {user.username} REACTIVADO - removido de blacklist")
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._send_whisper(uid, "✅ Ya no estás AFK, volviste al sistema normal."))
            except RuntimeError:
                # Si no hay loop corriendo (raro), ignora el whisper
                logger.debug("No running loop, cannot send whisper now.")

    async def _send_whisper(self, user_id: str, message: str):
        """Enviar whisper a usuario"""
        try:
            await self.bot.highrise.whisper(user_id, message)
            logger.debug(f"Whisper sent to {user_id}: {message}")
        except Exception as e:
            logger.error(f"Error sending whisper to {user_id}: {e}")

    # ==================== SISTEMA MODERACIÓN ====================

    def _normalize_text(self, text: str) -> str:
        """Normalizar texto para detección: lowercase, quitar símbolos, reducir letras repetidas"""
        text = text.lower()
        text = ''.join(c for c in text if c.isalpha() or c.isspace())
        text = re.sub(r'([a-z])\1{2,}', r'\1', text)
        return text

    def _check_bad_words(self, text: str) -> bool:
        normalized = self._normalize_text(text)
        words = normalized.split()
        for word in words:
            for bad_word in self.bad_words:
                if bad_word in word:
                    return True
        return False

    async def _apply_moderation_strike(self, user: User):
        """Aplicar strike de moderación y ejecutar sanciones"""
        uid = str(user.id)
        username = user.username

        if uid not in self.user_strikes:
            self.user_strikes[uid] = 0
        self.user_strikes[uid] += 1
        strikes = self.user_strikes[uid]

        if strikes == 1:
            logger.warning(f"⚠️ [WARN] {username} - Lenguaje inapropiado (strike 1)")
            await self._send_whisper(uid, "⚠️ Cuidá el lenguaje, estamos para pasarla bien.")

        elif strikes == 2:
            mute_duration = 120  # 2 minutos
            unmute_time = time.time() + mute_duration
            self.muted_users[uid] = unmute_time
            logger.error(f"🔇 [MUTE] {username} por 120s - strike 2")
            await self._send_whisper(uid, "🔇 Estás muteado por 2 minutos por lenguaje inapropiado.")

        elif strikes >= 3:
            mute_duration = 600  # 10 minutos
            unmute_time = time.time() + mute_duration
            self.muted_users[uid] = unmute_time
            logger.error(f"🔇 [MUTE EXTENDIDO] {username} por 600s - strike 3+")
            await self._send_whisper(uid, "🔕 Mute extendido por 10 minutos por reincidencia.")

    async def moderation_monitor(self):
        """Monitor de desmuteado automático - corre cada 30 segundos"""
        try:
            while True:
                await asyncio.sleep(30)
                current_time = time.time()

                for uid, unmute_time in list(self.muted_users.items()):
                    if current_time >= unmute_time:
                        del self.muted_users[uid]
                        logger.info(f"✅ [UNMUTE] UID {uid}")
                        await self._send_whisper(uid, "✅ Ya podés hablar de nuevo. Gracias por respetar.")
        except asyncio.CancelledError:
            logger.info("Moderation monitor cancelled")
            return
        except Exception as e:
            logger.error(f"Error in moderation monitor: {e}")

    async def afk_monitor(self):
        """Monitor AFK - corre cada 60 segundos"""
        try:
            while True:
                await asyncio.sleep(60)
                current_time = time.time()

                for uid, activity_data in list(self.user_activity.items()):
                    time_inactive = current_time - activity_data["last_active"]
                    username = activity_data["username"]

                    if time_inactive >= 300 and uid not in self.afk_warned and uid not in self.blacklist:
                        logger.warning(f"⚠️ {username} (UID: {uid}) - AFK ADVERTENCIA (inactivo {time_inactive:.0f}s)")
                        self.afk_warned.add(uid)
                        await self._send_whisper(uid, "⚠️ Estás inactivo. Escribí algo o movete o vas a ser bloqueado del sistema de props.")

                    elif time_inactive >= 420 and uid not in self.blacklist:
                        logger.error(f"🚫 {username} (UID: {uid}) - AFK BLOQUEADO (inactivo {time_inactive:.0f}s)")
                        self.blacklist.add(uid)
                        self.afk_warned.discard(uid)
                        await self._send_whisper(uid, "🚫 Estás bloqueado del sistema de props por inactividad.")
        except asyncio.CancelledError:
            logger.info("AFK monitor cancelled")
            return
        except Exception as e:
            logger.error(f"Error in AFK monitor: {e}")


class HighriseBot(BaseBot):
    def __init__(self):
        super().__init__()
        self.dispatcher = CommandDispatcher(self)
        self.owner_id = os.getenv("OWNER_ID", "")
        self.bot_id = None
        logger.info(f"HighriseBot initialized with owner_id: {self.owner_id}")

    async def on_start(self, session_metadata):
        try:
            self.bot_id = session_metadata.user_id
            logger.info(f"Bot started in room: {session_metadata.room_info.room_name}")
            logger.info(f"Bot ID: {self.bot_id}")

            # Iniciar monitores
            logger.info("🟢 AFK Monitor starting")
            self.dispatcher.afk_monitor_task = asyncio.create_task(self.dispatcher.afk_monitor())
            logger.info("🟢 Moderation Monitor starting")
            self.dispatcher.moderation_monitor_task = asyncio.create_task(self.dispatcher.moderation_monitor())

            await self.highrise.chat("Bot is online!")
        except Exception as e:
            logger.error(f"Error in on_start: {e}")

    async def on_chat(self, user: User, message: str):
        try:
            # Registrar actividad por chat
            self.dispatcher.update_user_activity(user)

            logger.debug(f"on_chat from {user.username} (ID: {user.id}): {message}")
            # Pasar el mensaje tal cual al dispatcher; dispatcher decide si es comando ("/") o telepoint
            await self.dispatcher.dispatch(user, message)
        except Exception as e:
            logger.error(f"Error in on_chat: {e}")

    async def on_whisper(self, user: User, message: str):
        try:
            logger.debug(f"on_whisper from {user.username}: {message}")
            # Dejar que dispatcher maneje "/" si existe
            await self.dispatcher.dispatch(user, message)
        except Exception as e:
            logger.error(f"Error in on_whisper: {e}")

    async def on_user_join(self, user: User, position: Position | AnchorPosition):
        try:
            self.dispatcher.update_user_activity(user)
            logger.info(f"User joined: {user.username} (ID: {user.id})")
            await self.highrise.chat(f"Bienvenido {user.username}!")
        except Exception as e:
            logger.error(f"Error in on_user_join: {e}")

    async def on_user_leave(self, user: User):
        try:
            logger.info(f"User left: {user.username}")
        except Exception as e:
            logger.error(f"Error in on_user_leave: {e}")

    async def on_user_move(self, user: User, destination: Position | AnchorPosition):
        """Rastrear posición del bot para follow + actualizar actividad"""
        try:
            self.dispatcher.update_user_activity(user)
            if str(user.id) == str(self.bot_id):
                self.dispatcher.bot_position = destination
                logger.debug(f"Bot position updated: {destination}")

            logger.debug(f"User moved: {user.username} to {destination}")
        except Exception as e:
            logger.error(f"Error in on_user_move: {e}")


def main():
    try:
        bot_token = os.getenv("BOT_TOKEN")
        room_id = os.getenv("ROOM_ID")

        if not bot_token or not room_id:
            logger.warning("BOT_TOKEN or ROOM_ID not set - keepalive only")

        flask_thread = threading.Thread(target=run_flask, daemon=True)
        flask_thread.start()
        logger.info("Flask keepalive started on 0.0.0.0:8080")

        if bot_token and room_id:
            logger.info(f"Starting Highrise bot for room {room_id}...")
            result = subprocess.run(["highrise", "main:HighriseBot", room_id, bot_token], capture_output=True, text=True)
            if result.returncode != 0:
                logger.error(f"Bot exited with code {result.returncode}")
                if result.stderr:
                    logger.error(f"STDERR: {result.stderr}")
        else:
            logger.info("Keepalive mode - waiting...")
            shutdown_event = threading.Event()
            shutdown_event.wait()

    except KeyboardInterrupt:
        logger.info("Shutdown requested...")
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        raise


if __name__ == "__main__":
    main()