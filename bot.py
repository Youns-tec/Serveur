import os
import re
import json
import asyncio
import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

# ================= CONFIGURATION =================
TOKEN = os.getenv("DISCORD_TOKEN")
CODE_SECRET = os.getenv("CODE_SECRET", "TEST1234")

# Rôles
NOM_ROLE_NON_VERIFIE = "Non-vérifié"
NOM_ROLE_CANDIDAT = "candidat"

# Tous les rôles considérés comme "VA" (accès aux salons principaux)
ROLES_VA = [
    "candidat",
    "va traffic",
    "va trial",
    "va elite",
]

# Rôles du staff qui voient TOUS les salons privés VA
ROLES_STAFF = [
    "TEAM LEADER",
    "manager va",
    "CEO",
]

# Design des salons VA
NOM_CATEGORIE_VA = "——🟡——"
FORMAT_SALON_VA = "╰🟡・{pseudo}"

NOM_SALON_ACCUEIL = "accueil-verification"
NOM_SALON_VOC_FORMATION = "formations"

HEURES_POST_RAW = os.getenv("HEURES_POST", "08:00,14:00,20:00")
HEURES_POST = []
for _h in HEURES_POST_RAW.split(","):
    _h = _h.strip()
    if ":" in _h:
        try:
            _hh, _mm = _h.split(":")
            HEURES_POST.append((int(_hh), int(_mm)))
        except ValueError:
            pass
if not HEURES_POST:
    HEURES_POST = [(8, 0), (14, 0), (20, 0)]

TIMEZONE = ZoneInfo("Europe/Paris")
PLANIFIER_FILE = Path(__file__).parent / "calls_planifies.json"

JOURS_FR = {
    "lundi": 0, "mardi": 1, "mercredi": 2, "jeudi": 3,
    "vendredi": 4, "samedi": 5, "dimanche": 6,
    "lun": 0, "mar": 1, "mer": 2, "jeu": 3, "ven": 4, "sam": 5, "dim": 6,
}
# =================================================

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


# ---------- Persistance des calls planifiés ----------
def charger_planifications():
    if PLANIFIER_FILE.exists():
        try:
            with open(PLANIFIER_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            data.setdefault("next_id", 1)
            data.setdefault("prochains", [])
            data.setdefault("recurrents", [])
            return data
        except (json.JSONDecodeError, OSError):
            pass
    return {"next_id": 1, "prochains": [], "recurrents": []}


def sauvegarder_planifications(data):
    try:
        with open(PLANIFIER_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"⚠️ Impossible de sauvegarder les planifications : {e}")


# ---------- Fonctions utilitaires ----------
def get_roles_par_noms(guild: discord.Guild, noms):
    return [r for nom in noms if (r := discord.utils.get(guild.roles, name=nom))]


async def get_or_create_role(guild: discord.Guild, name: str):
    role = discord.utils.get(guild.roles, name=name)
    if not role:
        role = await guild.create_role(name=name, reason="Création auto par le bot")
        print(f"Rôle créé : {name}")
    return role


async def set_perm_if_needed(channel, target, **perms):
    """Modifie les permissions UNIQUEMENT si elles ne sont pas déjà comme voulu."""
    current = channel.overwrites_for(target)
    needs_update = False
    for perm, value in perms.items():
        if getattr(current, perm) != value:
            needs_update = True
            break
    if needs_update:
        try:
            await channel.set_permissions(target, **perms)
            await asyncio.sleep(0.8)  # petite pause anti rate-limit
        except discord.Forbidden:
            print(f"⚠️ Permission refusée sur {channel.name} pour {target}")


async def get_or_create_category(guild: discord.Guild, name: str):
    cat = discord.utils.get(guild.categories, name=name)
    if not cat:
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True,
                manage_permissions=True, read_message_history=True,
            ),
        }
        cat = await guild.create_category(
            name=name, overwrites=overwrites, reason="Création auto par le bot"
        )
        print(f"Catégorie créée : {name}")
    else:
        await set_perm_if_needed(
            cat, guild.me, view_channel=True, send_messages=True,
            manage_channels=True, manage_permissions=True,
            read_message_history=True,
        )
    return cat


async def get_or_create_accueil(guild: discord.Guild, role_non_verifie: discord.Role):
    salon = discord.utils.get(guild.text_channels, name=NOM_SALON_ACCUEIL)
    if not salon:
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            role_non_verifie: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True,
                manage_permissions=True, read_message_history=True,
            ),
        }
        salon = await guild.create_text_channel(
            name=NOM_SALON_ACCUEIL, overwrites=overwrites,
            topic="Regarde la vidéo et tape le code secret ici.",
            reason="Création auto par le bot",
        )
        print(f"Salon d'accueil créé : #{NOM_SALON_ACCUEIL}")
    return salon


def get_salons_va(guild: discord.Guild):
    categorie = discord.utils.get(guild.categories, name=NOM_CATEGORIE_VA)
    return categorie.text_channels if categorie else []


def resoudre_vocal(guild: discord.Guild, contenu: str):
    reste = contenu
    for cid in re.findall(r"<#(\d+)>", contenu):
        ch = guild.get_channel(int(cid))
        if isinstance(ch, discord.VoiceChannel):
            return ch, contenu.replace(f"<#{cid}>", "").strip()
    vocal = discord.utils.get(guild.voice_channels, name=NOM_SALON_VOC_FORMATION)
    return vocal, reste.strip()


async def envoyer_call_formation(guild: discord.Guild, vocal_id, message_formation: str):
    vocal = guild.get_channel(vocal_id) if vocal_id else None
    if not isinstance(vocal, discord.VoiceChannel):
        vocal = discord.utils.get(guild.voice_channels, name=NOM_SALON_VOC_FORMATION)
    if vocal is None:
        return False

    lien = vocal.mention
    try:
        invite = await vocal.create_invite(
            max_age=3600, max_uses=0, reason="Call de formation"
        )
        lien = invite.url
    except (discord.Forbidden, discord.HTTPException):
        pass

    embed = discord.Embed(
        title="🔔 CALL DE FORMATION EN COURS",
        description=f"{message_formation}\n\n👉 **Rejoindre l'appel :** {lien}",
        color=discord.Color.red(),
    )
    embed.set_footer(text="Envoyé automatiquement par le bot")

    for salon in get_salons_va(guild):
        try:
            await salon.send(content="@here", embed=embed)
            await asyncio.sleep(0.5)
        except discord.Forbidden:
            pass
    return True


# ---------- Commande !setup ----------
@bot.command(name="setup")
@commands.has_permissions(administrator=True)
async def setup(ctx):
    guild = ctx.guild
    await ctx.send("⏳ Configuration en cours, merci de patienter...")

    role_non_verifie = await get_or_create_role(guild, NOM_ROLE_NON_VERIFIE)
    await get_or_create_role(guild, NOM_ROLE_CANDIDAT)

    roles_va = get_roles_par_noms(guild, ROLES_VA)
    roles_staff = get_roles_par_noms(guild, ROLES_STAFF)

    ancienne_cat = discord.utils.get(guild.categories, name="Salons Privés VA")
    if ancienne_cat and ancienne_cat.name != NOM_CATEGORIE_VA:
        try:
            await ancienne_cat.edit(name=NOM_CATEGORIE_VA)
        except discord.Forbidden:
            pass

    cat_va = await get_or_create_category(guild, NOM_CATEGORIE_VA)

    await set_perm_if_needed(cat_va, guild.default_role, view_channel=False)
    await set_perm_if_needed(cat_va, role_non_verifie, view_channel=False)
    for r in roles_va:
        await set_perm_if_needed(cat_va, r, view_channel=False)
    for r in roles_staff:
        await set_perm_if_needed(cat_va, r, view_channel=True)

    salon_accueil = await get_or_create_accueil(guild, role_non_verifie)

    for channel in guild.channels:
        if channel.id == salon_accueil.id:
            continue
        if isinstance(channel, discord.CategoryChannel) and channel.id == cat_va.id:
            continue
        if not isinstance(channel, discord.CategoryChannel) and getattr(channel, "category_id", None) == cat_va.id:
            continue

        await set_perm_if_needed(channel, guild.default_role, view_channel=False)
        await set_perm_if_needed(channel, role_non_verifie, view_channel=False)
        for r in roles_va:
            await set_perm_if_needed(channel, r, view_channel=True)

    await ctx.send(
        f"✅ **Setup terminé !**\n"
        f"- Rôle d'accueil : `{NOM_ROLE_NON_VERIFIE}`\n"
        f"- Rôle après code : `{NOM_ROLE_CANDIDAT}`\n"
        f"- Rôles VA autorisés : {', '.join(f'`{r.name}`' for r in roles_va) or 'aucun'}\n"
        f"- Catégorie VA : `{NOM_CATEGORIE_VA}`\n"
        f"- Salon d'accueil : {salon_accueil.mention}\n"
        f"💡 Utilise `!lien-accueil` pour générer un lien direct vers ce salon."
    )


# ---------- Commande !lien-accueil ----------
@bot.command(name="lien-accueil")
@commands.has_permissions(administrator=True)
async def lien_accueil(ctx):
    """Génère un lien d'invitation qui mène directement au salon d'accueil."""
    salon = discord.utils.get(ctx.guild.text_channels, name=NOM_SALON_ACCUEIL)
    if not salon:
        await ctx.send(f"❌ Le salon `{NOM_SALON_ACCUEIL}` est introuvable. Lance `!setup` d'abord.")
        return

    try:
        invite = await salon.create_invite(
            max_age=0,          # 0 = n'expire jamais
            max_uses=0,         # 0 = utilisations illimitées
            unique=True,
            reason="Lien d'accueil généré par le bot"
        )
        await ctx.send(
            f"✅ Voici le lien d'invitation qui mène directement à {salon.mention} :\n"
            f"**{invite.url}**"
        )
    except discord.Forbidden:
        await ctx.send(
            "❌ Le bot n'a pas la permission **Créer une invitation** sur ce salon."
        )
    except discord.HTTPException as e:
        await ctx.send(f"❌ Impossible de créer l'invitation : `{e}`")


@bot.event
async def on_ready():
    print(f"✅ Bot connecté en tant que {bot.user}")
    if not rappel_quotidien.is_running():
        rappel_quotidien.start()
    if not verifier_calls_planifies.is_running():
        verifier_calls_planifies.start()


@bot.event
async def on_member_join(member: discord.Member):
    role_non_verifie = discord.utils.get(member.guild.roles, name=NOM_ROLE_NON_VERIFIE)
    if role_non_verifie:
        try:
            await member.add_roles(role_non_verifie)
        except discord.Forbidden:
            pass
    salon_accueil = discord.utils.get(member.guild.text_channels, name=NOM_SALON_ACCUEIL)
    if salon_accueil:
        try:
            await salon_accueil.send(
                f"👋 Bienvenue {member.mention} ! Regarde la vidéo et tape le code secret ici pour devenir candidat."
            )
        except discord.Forbidden:
            pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    if message.channel.name.lower() == NOM_SALON_ACCUEIL.lower():
        if message.content.strip() == CODE_SECRET:
            guild = message.guild
            member = message.author
            role_non_verifie = discord.utils.get(guild.roles, name=NOM_ROLE_NON_VERIFIE) or await get_or_create_role(guild, NOM_ROLE_NON_VERIFIE)
            role_candidat = discord.utils.get(guild.roles, name=NOM_ROLE_CANDIDAT) or await get_or_create_role(guild, NOM_ROLE_CANDIDAT)

            if role_non_verifie in member.roles:
                await member.remove_roles(role_non_verifie)
            if role_candidat not in member.roles:
                await member.add_roles(role_candidat)

            try:
                await message.delete()
            except discord.Forbidden:
                pass

            categorie = await get_or_create_category(guild, NOM_CATEGORIE_VA)
            nom_salon = FORMAT_SALON_VA.format(pseudo=member.name.lower())
            salon_existant = discord.utils.get(categorie.text_channels, name=nom_salon)

            roles_staff = get_roles_par_noms(guild, ROLES_STAFF)
            roles_va = get_roles_par_noms(guild, ROLES_VA)

            if not salon_existant:
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    member: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True,
                        attach_files=True, read_message_history=True,
                    ),
                    guild.me: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, manage_channels=True,
                        manage_permissions=True, read_message_history=True,
                    ),
                }
                for r in roles_va:
                    overwrites[r] = discord.PermissionOverwrite(view_channel=False)
                for r in roles_staff:
                    overwrites[r] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

                salon_existant = await guild.create_text_channel(
                    name=nom_salon, category=categorie, overwrites=overwrites
                )
                await salon_existant.send(
                    f"🎉 Bienvenue {member.mention} ! Tu es maintenant **candidat**. Voici ton salon privé de VA."
                )
            else:
                await salon_existant.set_permissions(
                    member, view_channel=True, send_messages=True,
                    attach_files=True, read_message_history=True,
                )
                await salon_existant.send(f"✅ {member.mention} a débloqué son accès (candidat).")

            confirmation = await message.channel.send(
                f"✅ {member.mention}, code validé ! Tu es maintenant **candidat** et tu as accès à ton salon privé."
            )
            await asyncio.sleep(5)
            try:
                await confirmation.delete()
            except discord.NotFound:
                pass

    await bot.process_commands(message)


# ---------- Commande de promotion ----------
@bot.command(name="promouvoir")
@commands.has_permissions(administrator=True)
async def promouvoir(ctx, membre: discord.Member, *, nouveau_role: str):
    role_cible = discord.utils.get(ctx.guild.roles, name=nouveau_role)
    if not role_cible:
        await ctx.send(f"❌ Le rôle `{nouveau_role}` n'existe pas. Rôles valides : {', '.join(ROLES_VA)}")
        return

    roles_va_objets = get_roles_par_noms(ctx.guild, ROLES_VA)
    a_retirer = [r for r in roles_va_objets if r in membre.roles and r.id != role_cible.id]

    if a_retirer:
        await membre.remove_roles(*a_retirer, reason="Promotion VA")
    if role_cible not in membre.roles:
        await membre.add_roles(role_cible, reason="Promotion VA")

    await ctx.send(
        f"✅ {membre.mention} a été promu au rôle **{role_cible.name}** ! (fin de période d'essai)"
    )


# ---------- Rappels de poste automatiques ----------
@tasks.loop(minutes=1)
async def rappel_quotidien():
    now = datetime.datetime.now(TIMEZONE)
    if (now.hour, now.minute) in HEURES_POST:
        for guild in bot.guilds:
            embed = discord.Embed(
                title="⏰ C'est l'heure de poster !",
                description="N'oubliez pas de publier votre contenu du jour dans votre salon.",
                color=discord.Color.blue(),
            )
            for salon in get_salons_va(guild):
                try:
                    await salon.send(embed=embed)
                    await asyncio.sleep(0.5)
                except discord.Forbidden:
                    pass


# ---------- Vérification des calls planifiés ----------
@tasks.loop(minutes=1)
async def verifier_calls_planifies():
    now = datetime.datetime.now(TIMEZONE)
    data = charger_planifications()
    modifie = False

    for call in list(data["prochains"]):
        try:
            dt = datetime.datetime.strptime(call["date"], "%Y-%m-%d %H:%M").replace(tzinfo=TIMEZONE)
        except (ValueError, KeyError):
            data["prochains"].remove(call)
            modifie = True
            continue
        if now >= dt:
            guild = bot.get_guild(call["guild_id"])
            if guild:
                await envoyer_call_formation(guild, call.get("vocal_id"), call["message"])
            data["prochains"].remove(call)
            modifie = True

    for call in data["recurrents"]:
        if now.weekday() == call.get("jour"):
            try:
                h, m = map(int, call["heure"].split(":"))
            except (ValueError, KeyError):
                continue
            if now.hour == h and now.minute == m:
                guild = bot.get_guild(call["guild_id"])
                if guild:
                    await envoyer_call_formation(guild, call.get("vocal_id"), call["message"])

    if modifie:
        sauvegarder_planifications(data)


# ---------- Commandes manuelles ----------
@bot.command(name="call-formation")
@commands.has_permissions(administrator=True)
async def call_formation(ctx, *, contenu: str = ""):
    vocal, message = resoudre_vocal(ctx.guild, contenu)
    if vocal is None:
        await ctx.send(f"❌ Aucun salon vocal nommé `{NOM_SALON_VOC_FORMATION}` trouvé.")
        return
    message = message or "La session de formation commence !"
    await envoyer_call_formation(ctx.guild, vocal.id, message)
    await ctx.send("✅ Notification envoyée dans tous les salons VA avec le lien de l'appel.")


@bot.command(name="rappel-post")
@commands.has_permissions(administrator=True)
async def rappel_post(ctx):
    salons = get_salons_va(ctx.guild)
    embed = discord.Embed(
        title="⏰ Rappel : Il est l'heure de poster !",
        description="Merci de publier votre contenu dans votre salon privé.",
        color=discord.Color.green(),
    )
    for salon in salons:
        try:
            await salon.send(embed=embed)
            await asyncio.sleep(0.5)
        except discord.Forbidden:
            pass
    await ctx.send(f"✅ Rappel envoyé dans {len(salons)} salons.")


@bot.command(name="heures-post")
async def heures_post(ctx):
    heures = ", ".join(f"`{h:02d}:{m:02d}`" for h, m in HEURES_POST)
    await ctx.send(f"⏰ Heures de poste configurées : {heures}")


@bot.command(name="planifier-call")
@commands.has_permissions(administrator=True)
async def planifier_call(ctx, date: str, heure: str, *, contenu: str = ""):
    try:
        dt = datetime.datetime.strptime(f"{date} {heure}", "%d/%m/%Y %H:%M").replace(tzinfo=TIMEZONE)
    except ValueError:
        await ctx.send("❌ Format invalide. Utilise : `!planifier-call JJ/MM/AAAA HH:MM message [#vocal]`")
        return
    if dt <= datetime.datetime.now(TIMEZONE):
        await ctx.send("❌ Cette date est déjà passée.")
        return
    vocal, message = resoudre_vocal(ctx.guild, contenu)
    if vocal is None:
        await ctx.send(f"❌ Aucun salon vocal `{NOM_SALON_VOC_FORMATION}`.")
        return
    message = message or "La session de formation commence !"
    data = charger_planifications()
    cid = data["next_id"]
    data["next_id"] += 1
    data["prochains"].append({
        "id": cid, "date": dt.strftime("%Y-%m-%d %H:%M"),
        "message": message, "vocal_id": vocal.id, "guild_id": ctx.guild.id,
    })
    sauvegarder_planifications(data)
    await ctx.send(f"✅ Call planifié **#{cid}** pour le **{dt.strftime('%d/%m/%Y à %H:%M')}**")


@bot.command(name="planifier-call-hebdo")
@commands.has_permissions(administrator=True)
async def planifier_call_hebdo(ctx, jour: str, heure: str, *, contenu: str = ""):
    jour_key = jour.lower().strip()
    if jour_key not in JOURS_FR:
        await ctx.send("❌ Jour invalide (lundi, mardi, ...).")
        return
    try:
        h, m = map(int, heure.split(":"))
        datetime.time(h, m)
    except ValueError:
        await ctx.send("❌ Heure invalide (HH:MM).")
        return
    vocal, message = resoudre_vocal(ctx.guild, contenu)
    if vocal is None:
        await ctx.send(f"❌ Aucun salon vocal `{NOM_SALON_VOC_FORMATION}`.")
        return
    message = message or "La session de formation commence !"
    data = charger_planifications()
    cid = data["next_id"]
    data["next_id"] += 1
    data["recurrents"].append({
        "id": cid, "jour": JOURS_FR[jour_key], "heure": f"{h:02d}:{m:02d}",
        "message": message, "vocal_id": vocal.id, "guild_id": ctx.guild.id,
    })
    sauvegarder_planifications(data)
    await ctx.send(f"✅ Call hebdo **#{cid}** chaque **{jour_key}** à **{h:02d}:{m:02d}**")


@bot.command(name="liste-calls")
async def liste_calls(ctx):
    data = charger_planifications()
    embeds = []
    if data["prochains"]:
        desc = [f"`#{c['id']}` — **{c['date']}** — *{c['message']}*" for c in sorted(data["prochains"], key=lambda x: x["date"])]
        embeds.append(discord.Embed(title="📅 Calls ponctuels", description="\n".join(desc), color=discord.Color.blue()))
    if data["recurrents"]:
        jours_inv = {v: k for k, v in JOURS_FR.items() if len(k) > 3}
        desc = [f"`#{c['id']}` — chaque **{jours_inv.get(c['jour'])}** à **{c['heure']}** — *{c['message']}*" for c in data["recurrents"]]
        embeds.append(discord.Embed(title="🔁 Calls hebdo", description="\n".join(desc), color=discord.Color.purple()))
    if not embeds:
        await ctx.send("ℹ️ Aucun call planifié.")
        return
    for e in embeds:
        await ctx.send(embed=e)


@bot.command(name="annuler-call")
@commands.has_permissions(administrator=True)
async def annuler_call(ctx, call_id: int):
    data = charger_planifications()
    for section in ("prochains", "recurrents"):
        for c in list(data[section]):
            if c["id"] == call_id:
                data[section].remove(c)
                sauvegarder_planifications(data)
                await ctx.send(f"✅ Call **#{call_id}** annulé.")
                return
    await ctx.send(f"❌ Aucun call avec l'ID **#{call_id}**.")


bot.run(TOKEN)