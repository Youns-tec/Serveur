import os
import datetime
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

# ================= CONFIGURATION (via .env ou Railway Variables) =================
TOKEN = os.getenv("DISCORD_TOKEN")
CODE_SECRET = os.getenv("CODE_SECRET", "MON_CODE_SECRET")

ROLE_NON_VERIFIE_ID = int(os.getenv("ROLE_NON_VERIFIE_ID", "0"))
ROLE_VERIFIE_ID = int(os.getenv("ROLE_VERIFIE_ID", "0"))
SALON_ACCUEIL_ID = int(os.getenv("SALON_ACCUEIL_ID", "0"))
CATEGORIE_VA_ID = int(os.getenv("CATEGORIE_VA_ID", "0"))

HEURE_RAPPEL = int(os.getenv("HEURE_RAPPEL", "14"))
MINUTE_RAPPEL = int(os.getenv("MINUTE_RAPPEL", "0"))
TIMEZONE = ZoneInfo("Europe/Paris")
# =================================================================================

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print(f"✅ Bot connecté en tant que {bot.user}")
    if not rappel_quotidien.is_running():
        rappel_quotidien.start()


# 1. Arrivée d'un nouveau membre -> Rôle Non-vérifié
@bot.event
async def on_member_join(member: discord.Member):
    role_non_verifie = member.guild.get_role(ROLE_NON_VERIFIE_ID)
    if role_non_verifie:
        await member.add_roles(role_non_verifie)

    salon_accueil = member.guild.get_channel(SALON_ACCUEIL_ID)
    if salon_accueil:
        await salon_accueil.send(
            f"👋 Bienvenue {member.mention} ! Regarde la vidéo et tape le code secret ici pour débloquer le serveur."
        )


# 2. Vérification par code secret
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    if message.channel.id == SALON_ACCUEIL_ID:
        if message.content.strip() == CODE_SECRET:
            guild = message.guild
            member = message.author

            role_non_verifie = guild.get_role(ROLE_NON_VERIFIE_ID)
            role_verifie = guild.get_role(ROLE_VERIFIE_ID)

            if role_non_verifie and role_non_verifie in member.roles:
                await member.remove_roles(role_non_verifie)
            if role_verifie and role_verifie not in member.roles:
                await member.add_roles(role_verifie)

            # Supprimer le message avec le code
            try:
                await message.delete()
            except discord.Forbidden:
                pass

            # Créer le salon privé du VA
            categorie = guild.get_channel(CATEGORIE_VA_ID)
            nom_salon = f"va-{member.name.lower()}"

            salon_existant = (
                discord.utils.get(categorie.text_channels, name=nom_salon)
                if categorie
                else None
            )

            if not salon_existant and categorie:
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    member: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, attach_files=True
                    ),
                    guild.me: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True
                    ),
                }
                salon_existant = await guild.create_text_channel(
                    name=nom_salon, category=categorie, overwrites=overwrites
                )
                await salon_existant.send(
                    f"🎉 Bienvenue {member.mention} ! Ceci est ton salon privé de VA."
                )
            elif salon_existant:
                await salon_existant.set_permissions(
                    member, view_channel=True, send_messages=True
                )
                await salon_existant.send(
                    f"✅ {member.mention} a débloqué son accès à son salon privé."
                )

            confirmation = await message.channel.send(
                f"✅ {member.mention}, code validé ! Tu as maintenant accès à tout le serveur."
            )
            await discord.utils.sleep_until(
                datetime.datetime.now(TIMEZONE) + datetime.timedelta(seconds=5)
            )
            try:
                await confirmation.delete()
            except discord.NotFound:
                pass

    await bot.process_commands(message)


# 3. Récupérer tous les salons VA
def get_salons_va(guild: discord.Guild):
    categorie = guild.get_channel(CATEGORIE_VA_ID)
    if categorie and isinstance(categorie, discord.CategoryChannel):
        return categorie.text_channels
    return []


# 4. Rappel quotidien automatique
@tasks.loop(minutes=1)
async def rappel_quotidien():
    now = datetime.datetime.now(TIMEZONE)
    if now.hour == HEURE_RAPPEL and now.minute == MINUTE_RAPPEL:
        for guild in bot.guilds:
            salons = get_salons_va(guild)
            embed = discord.Embed(
                title="⏰ C'est l'heure de poster !",
                description="N'oubliez pas de publier votre contenu du jour dans votre salon.",
                color=discord.Color.blue(),
            )
            for salon in salons:
                try:
                    await salon.send(embed=embed)
                except discord.Forbidden:
                    pass


# 5. Commande call de formation
@bot.command(name="call-formation")
@commands.has_permissions(administrator=True)
async def call_formation(
    ctx, *, message_formation: str = "La session de formation commence !"
):
    salons = get_salons_va(ctx.guild)
    embed = discord.Embed(
        title="🔔 CALL DE FORMATION EN COURS",
        description=f"{message_formation}\n\nRejoignez le salon vocal **📢 formations** dès maintenant !",
        color=discord.Color.red(),
    )
    embed.set_footer(text="Envoyé automatiquement par le bot")

    for salon in salons:
        try:
            await salon.send(content="@here", embed=embed)
        except discord.Forbidden:
            pass

    await ctx.send(f"✅ Notification envoyée dans {len(salons)} salons VA.")


# 6. Commande rappel manuel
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
        except discord.Forbidden:
            pass
    await ctx.send(f"✅ Rappel envoyé dans {len(salons)} salons.")


bot.run(TOKEN)
