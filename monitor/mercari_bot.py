#!/usr/bin/env python3
"""
Mercari Monitor Discord Bot - Clean Architecture
Single-file bot with embedded config management and slash commands
Controls the monitor via mercari_config.json (single source of truth)
"""
import discord
from discord import app_commands
from discord.ext import commands
import json
import asyncio
import aiofiles
import aiohttp
import os
import sys
from typing import Dict, List, Optional
from dataclasses import dataclass, asdict
from datetime import datetime


# ==================== CONFIGURATION ====================

# Bot token — set MERCARI_BOT_TOKEN env var in Railway dashboard
DISCORD_TOKEN = os.getenv('MERCARI_BOT_TOKEN')
if not DISCORD_TOKEN:
    raise RuntimeError("MERCARI_BOT_TOKEN environment variable is not set")
CONTROL_CHANNEL_ID = int(os.getenv('CONTROL_CHANNEL_ID', '1455053351854149816'))

# Config file path — DATA_DIR env var points to Railway Volume; falls back to script dir locally
_data_dir = os.environ.get('DATA_DIR', os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(_data_dir, 'mercari_config.json')

# Available filter types
FILTER_TYPES = {
    'no_filter': 'No filtering - all products qualify',
    'brown_color': 'Brown/beige color filtering',
    'black_color': 'Black color filtering',
    'white_color': 'White color filtering',
    'pink_color': 'Pink color filtering',
    'under_50_usd': 'Under $50 USD price filtering',
    'pastel_filter': 'Pastel colors filtering',
    'cami_dress_filter': 'Cami dress specific filtering',
    'keyword_filter': 'Keyword must appear in title/description',
}


# ==================== EMBEDDED CONFIG MANAGER ====================

@dataclass
class SearchFilter:
    """Represents a search filter configuration"""
    type: str
    description: str
    keyword: Optional[str] = None


@dataclass
class SearchConfig:
    """Represents a single search configuration"""
    id: int
    term: str
    group: str
    channel_id: int
    filter: Optional[SearchFilter]
    brand_id: Optional[int] = None
    scope_to_brand: bool = False   # when True, the keyword search is restricted
                                   # to brand_id (monitor intersects them) and
                                   # this entry is excluded from brand fan-out
    enabled: bool = True
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now().isoformat()
        if not self.updated_at:
            self.updated_at = datetime.now().isoformat()


class MercariConfig:
    """Async configuration manager embedded in bot"""

    def __init__(self, config_file: str = CONFIG_FILE):
        self.config_file = config_file
        self.lock = asyncio.Lock()
        self.searches: List[SearchConfig] = []
        self.channels: Dict[str, int] = {}
        self._load_sync()

    def _load_sync(self):
        """Synchronous load for initialization"""
        try:
            with open(self.config_file, 'r', encoding='utf-8-sig') as f:
                data = json.load(f)

            self.searches = []
            for s in data.get('searches', []):
                search_dict = s.copy()
                if search_dict.get('filter') and isinstance(search_dict['filter'], dict):
                    filter_data = search_dict['filter']
                    search_dict['filter'] = SearchFilter(
                        type=filter_data.get('type', 'no_filter'),
                        description=filter_data.get('description', ''),
                        keyword=filter_data.get('keyword')
                    )
                else:
                    search_dict['filter'] = None
                self.searches.append(SearchConfig(**search_dict))

            self.channels = data.get('channels', {})
            print(f"Loaded {len(self.searches)} searches from config")
        except FileNotFoundError:
            print(f"Config file not found: {self.config_file}")
            self.searches = []
            self.channels = {}
        except Exception as e:
            print(f"Error loading config: {e}")
            import traceback
            traceback.print_exc()

    async def _save(self):
        """Save configuration to JSON file (called while holding lock)"""
        try:
            searches_data = []
            for s in self.searches:
                search_dict = asdict(s)
                searches_data.append(search_dict)

            # Update channels dict from searches
            self.channels = {}
            for s in self.searches:
                if s.enabled and s.group not in self.channels:
                    self.channels[s.group] = s.channel_id

            data = {
                'searches': searches_data,
                'channels': self.channels,
                'last_updated': datetime.now().isoformat()
            }

            async with aiofiles.open(self.config_file, 'w', encoding='utf-8') as f:
                await f.write(json.dumps(data, ensure_ascii=False, indent=2))

            print(f"Saved config with {len(self.searches)} searches")
        except Exception as e:
            print(f"Error saving config: {e}")
            raise

    async def add_search(self, term: str, group: str, channel_id: int,
                         filter_type: str = 'no_filter', brand_id: Optional[int] = None,
                         keyword: Optional[str] = None) -> SearchConfig:
        """Add a new search configuration"""
        async with self.lock:
            new_id = max([s.id for s in self.searches], default=0) + 1

            if filter_type == 'keyword_filter' and keyword:
                filter_desc = f"Keyword: {keyword}"
            else:
                filter_desc = FILTER_TYPES.get(filter_type, f"{filter_type} filtering")

            search = SearchConfig(
                id=new_id,
                term=term,
                group=group,
                channel_id=channel_id,
                filter=SearchFilter(type=filter_type, description=filter_desc,
                                    keyword=keyword if filter_type == 'keyword_filter' else None),
                brand_id=brand_id
            )

            self.searches.append(search)
            await self._save()
            return search

    async def remove_search(self, search_id: int) -> bool:
        """Remove a search by ID"""
        async with self.lock:
            initial_count = len(self.searches)
            self.searches = [s for s in self.searches if s.id != search_id]

            if len(self.searches) < initial_count:
                await self._save()
                return True
            return False

    async def update_search(self, search_id: int, **kwargs) -> Optional[SearchConfig]:
        """Update a search configuration"""
        async with self.lock:
            for search in self.searches:
                if search.id == search_id:
                    for key, value in kwargs.items():
                        if hasattr(search, key):
                            setattr(search, key, value)
                    search.updated_at = datetime.now().isoformat()
                    await self._save()
                    return search
            return None

    async def toggle_search(self, search_id: int, enabled: bool) -> Optional[SearchConfig]:
        """Enable or disable a search"""
        return await self.update_search(search_id, enabled=enabled)

    def get_search_by_id(self, search_id: int) -> Optional[SearchConfig]:
        """Get a search by ID"""
        return next((s for s in self.searches if s.id == search_id), None)

    def get_searches_by_group(self, group: str) -> List[SearchConfig]:
        """Get all searches for a group"""
        return [s for s in self.searches if s.group == group]

    def get_all_groups(self) -> List[str]:
        """Get all unique group names"""
        return list(set(s.group for s in self.searches))

    def get_stats(self) -> Dict:
        """Get monitoring statistics"""
        enabled = [s for s in self.searches if s.enabled]
        groups = set(s.group for s in enabled)
        channels = set(s.channel_id for s in enabled)

        return {
            'total_searches': len(self.searches),
            'enabled_searches': len(enabled),
            'disabled_searches': len(self.searches) - len(enabled),
            'total_groups': len(groups),
            'total_channels': len(channels)
        }


# ==================== DISCORD BOT ====================

# Initialize bot with intents
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix='!', intents=intents)

# Config manager instance
config = MercariConfig()


# ==================== HELPER FUNCTIONS ====================

def create_control_panel_embed():
    """Create the main control panel embed with stats"""
    stats = config.get_stats()

    embed = discord.Embed(
        title="Mercari Monitor Control Panel",
        description="Manage your Mercari search terms, filters, and channels\nUse `/search` and `/channel` commands or the buttons below",
        color=discord.Color.blue()
    )

    embed.add_field(
        name="Current Status",
        value=f"**Active Searches**: {stats['enabled_searches']}\n"
              f"**Disabled**: {stats['disabled_searches']}\n"
              f"**Groups**: {stats['total_groups']}\n"
              f"**Channels**: {stats['total_channels']}",
        inline=False
    )

    embed.add_field(
        name="Quick Commands",
        value="`/search add` - Add new search\n"
              "`/search list` - View all searches\n"
              "`/channel list` - View channels\n"
              "`/status` - Monitor status",
        inline=False
    )

    embed.set_footer(text="Config changes take effect within 15-30 seconds")
    return embed


def create_search_list_embed(searches: List[SearchConfig], page: int = 0, per_page: int = 8, title: str = "Searches"):
    """Create paginated search list embed"""
    if not searches:
        return discord.Embed(
            title="No Searches Found",
            description="No searches match your criteria",
            color=discord.Color.red()
        ), 0

    total_pages = (len(searches) - 1) // per_page + 1
    start_idx = page * per_page
    end_idx = start_idx + per_page
    page_searches = searches[start_idx:end_idx]

    embed = discord.Embed(
        title=f"{title} (Page {page + 1}/{total_pages})",
        color=discord.Color.blue()
    )

    for search in page_searches:
        status = "ON" if search.enabled else "OFF"
        filter_type = search.filter.type if search.filter else "no_filter"
        brand_info = f" (brand:{search.brand_id})" if search.brand_id else ""

        channel_mention = f"<#{search.channel_id}>"
        embed.add_field(
            name=f"[{status}] ID {search.id}: {search.term[:30]}{'...' if len(search.term) > 30 else ''}",
            value=f"**Group**: `{search.group}`{brand_info}\n**Filter**: `{filter_type}`\n**Channel**: {channel_mention}",
            inline=False
        )

    embed.set_footer(text=f"Total: {len(searches)} searches | Use /search edit <id> to modify")
    return embed, total_pages


# ==================== FILTER SELECT MENU ====================

class FilterSelect(discord.ui.Select):
    """Dropdown for selecting filter type"""

    def __init__(self, default_value: str = 'no_filter'):
        options = []
        for filter_type, description in FILTER_TYPES.items():
            options.append(discord.SelectOption(
                label=filter_type.replace('_', ' ').title(),
                value=filter_type,
                description=description[:100],
                default=(filter_type == default_value)
            ))

        super().__init__(
            placeholder="Select a filter type",
            min_values=1,
            max_values=1,
            options=options
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.selected_filter = self.values[0]
        await interaction.response.defer()


# ==================== VIEWS ====================

class ControlPanelView(discord.ui.View):
    """Main control panel with persistent buttons"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="View Searches", style=discord.ButtonStyle.primary, custom_id="cp_view_searches", emoji=None)
    async def view_searches(self, interaction: discord.Interaction, button: discord.ui.Button):
        searches = [s for s in config.searches if s.enabled]
        embed, total_pages = create_search_list_embed(searches, title="Active Searches")
        view = SearchListView(searches, page=0, total_pages=total_pages) if total_pages > 1 else None
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @discord.ui.button(label="Add Search", style=discord.ButtonStyle.success, custom_id="cp_add_search", emoji=None)
    async def add_search(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddSearchModal())

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, custom_id="cp_refresh", emoji=None)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = create_control_panel_embed()
        await interaction.response.edit_message(embed=embed)


class PageJumpModal(discord.ui.Modal, title="Go to Page"):
    """Modal for jumping to a specific page"""

    def __init__(self, view: 'SearchListView'):
        super().__init__()
        self.view = view
        self.page_input = discord.ui.TextInput(
            label=f"Enter page number (1-{view.total_pages})",
            placeholder=f"1-{view.total_pages}",
            required=True,
            max_length=4
        )
        self.add_item(self.page_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            page_num = int(self.page_input.value)
            if 1 <= page_num <= self.view.total_pages:
                self.view.page = page_num - 1  # Convert to 0-indexed
                self.view._update_buttons()
                embed, _ = create_search_list_embed(self.view.searches, self.view.page)
                await interaction.response.edit_message(embed=embed, view=self.view)
            else:
                await interaction.response.send_message(
                    f"Invalid page. Enter 1-{self.view.total_pages}",
                    ephemeral=True
                )
        except ValueError:
            await interaction.response.send_message("Please enter a valid number", ephemeral=True)


class SearchListView(discord.ui.View):
    """Paginated search list navigation with skip and jump"""

    def __init__(self, searches: List[SearchConfig], page: int = 0, total_pages: int = 1):
        super().__init__(timeout=180)
        self.searches = searches
        self.page = page
        self.total_pages = total_pages
        self._update_buttons()

    def _update_buttons(self):
        self.first_btn.disabled = (self.page == 0)
        self.prev_btn.disabled = (self.page == 0)
        self.page_btn.label = f"Page {self.page + 1}/{self.total_pages}"
        self.next_btn.disabled = (self.page >= self.total_pages - 1)
        self.last_btn.disabled = (self.page >= self.total_pages - 1)

    @discord.ui.button(label="◀◀", style=discord.ButtonStyle.secondary)
    async def first_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = 0
        self._update_buttons()
        embed, _ = create_search_list_embed(self.searches, self.page)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self._update_buttons()
        embed, _ = create_search_list_embed(self.searches, self.page)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.primary)
    async def page_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PageJumpModal(self))

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.total_pages - 1, self.page + 1)
        self._update_buttons()
        embed, _ = create_search_list_embed(self.searches, self.page)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="▶▶", style=discord.ButtonStyle.secondary)
    async def last_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = self.total_pages - 1
        self._update_buttons()
        embed, _ = create_search_list_embed(self.searches, self.page)
        await interaction.response.edit_message(embed=embed, view=self)


class AddSearchFilterView(discord.ui.View):
    """View for selecting filter when adding search"""

    def __init__(self, term: str, group: str, channel_id: int, brand_id: Optional[int] = None):
        super().__init__(timeout=60)
        self.term = term
        self.group = group
        self.channel_id = channel_id
        self.brand_id = brand_id
        self.selected_filter = 'no_filter'
        self.add_item(FilterSelect())

    @discord.ui.button(label="Confirm Add", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            search = await config.add_search(
                term=self.term,
                group=self.group,
                channel_id=self.channel_id,
                filter_type=self.selected_filter,
                brand_id=self.brand_id
            )

            embed = discord.Embed(
                title="Search Added Successfully",
                color=discord.Color.green()
            )
            embed.add_field(name="ID", value=str(search.id), inline=True)
            embed.add_field(name="Term", value=search.term, inline=True)
            embed.add_field(name="Group", value=search.group, inline=True)
            embed.add_field(name="Filter", value=self.selected_filter, inline=True)

            await interaction.response.edit_message(embed=embed, view=None)
        except Exception as e:
            await interaction.response.send_message(f"Error adding search: {e}", ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Add search cancelled.", embed=None, view=None)


class ConfirmDeleteView(discord.ui.View):
    """Confirmation for delete action"""

    def __init__(self, search_id: int):
        super().__init__(timeout=60)
        self.search_id = search_id

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        success = await config.remove_search(self.search_id)
        if success:
            embed = discord.Embed(
                title="Search Deleted",
                description=f"Search ID {self.search_id} has been deleted",
                color=discord.Color.green()
            )
        else:
            embed = discord.Embed(
                title="Delete Failed",
                description=f"Could not find search ID {self.search_id}",
                color=discord.Color.red()
            )
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Delete cancelled.", embed=None, view=None)


# ==================== MODALS ====================

class AddSearchModal(discord.ui.Modal, title="Add New Search"):
    """Modal for adding a new search"""

    search_term = discord.ui.TextInput(
        label="Search Term",
        placeholder="Enter Japanese search term (e.g., リズリサ スカパン)",
        required=True,
        max_length=100
    )

    group_name = discord.ui.TextInput(
        label="Group Name",
        placeholder="Enter group name (e.g., lizlisa)",
        required=True,
        max_length=50
    )

    channel_id = discord.ui.TextInput(
        label="Channel ID",
        placeholder="Right-click channel → Copy Channel ID",
        required=True,
        max_length=25
    )

    brand_id_input = discord.ui.TextInput(
        label="Brand ID (optional)",
        placeholder="Leave empty or enter Mercari brand ID (e.g., 72)",
        required=False,
        max_length=10
    )

    async def on_submit(self, interaction: discord.Interaction):
        # Validate channel ID
        try:
            channel_id_val = int(self.channel_id.value.strip())
        except ValueError:
            await interaction.response.send_message(
                "Invalid Channel ID. Must be a numeric ID (right-click channel → Copy Channel ID).",
                ephemeral=True
            )
            return

        # Parse brand_id
        brand_id = None
        if self.brand_id_input.value.strip():
            try:
                brand_id = int(self.brand_id_input.value.strip())
            except ValueError:
                await interaction.response.send_message(
                    "Invalid brand ID. Must be a number.",
                    ephemeral=True
                )
                return

        # Show filter selection view
        embed = discord.Embed(
            title="Select Filter Type",
            description=f"**Term**: {self.search_term.value}\n**Group**: {self.group_name.value}",
            color=discord.Color.blue()
        )

        view = AddSearchFilterView(
            term=self.search_term.value,
            group=self.group_name.value,
            channel_id=channel_id_val,
            brand_id=brand_id
        )

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class EditSearchModal(discord.ui.Modal, title="Edit Search"):
    """Modal for editing an existing search"""

    def __init__(self, search: SearchConfig):
        super().__init__()
        self.search_id = search.id

        self.search_term.default = search.term
        self.group_name.default = search.group
        self.channel_id.default = str(search.channel_id)
        self.filter_type.default = search.filter.type if search.filter else "no_filter"
        self.keyword_input.default = search.filter.keyword if search.filter and search.filter.keyword else ""

    search_term = discord.ui.TextInput(
        label="Search Term",
        required=True,
        max_length=100
    )

    group_name = discord.ui.TextInput(
        label="Group Name",
        required=True,
        max_length=50
    )

    channel_id = discord.ui.TextInput(
        label="Channel ID",
        required=True,
        max_length=25
    )

    filter_type = discord.ui.TextInput(
        label="Filter Type",
        placeholder="no_filter, brown_color, keyword_filter, etc.",
        required=True,
        max_length=30
    )

    keyword_input = discord.ui.TextInput(
        label="Keyword (only for keyword_filter)",
        placeholder="Required only for keyword_filter (e.g., ロリータ)",
        required=False,
        max_length=100
    )

    async def on_submit(self, interaction: discord.Interaction):
        filter_val = self.filter_type.value.strip()
        if filter_val not in FILTER_TYPES:
            await interaction.response.send_message(
                f"Invalid filter type: `{filter_val}`\nValid: {', '.join(FILTER_TYPES.keys())}",
                ephemeral=True
            )
            return

        keyword_val = self.keyword_input.value.strip() if self.keyword_input.value else None

        if filter_val == "keyword_filter" and not keyword_val:
            await interaction.response.send_message(
                "Error: Keyword is required when using `keyword_filter`.",
                ephemeral=True
            )
            return

        try:
            channel_id_val = int(self.channel_id.value.strip())
        except ValueError:
            await interaction.response.send_message("Invalid Channel ID. Must be a numeric ID.", ephemeral=True)
            return

        try:
            if filter_val == "keyword_filter" and keyword_val:
                filter_desc = f"Keyword: {keyword_val}"
            else:
                filter_desc = FILTER_TYPES.get(filter_val, f"{filter_val} filtering")

            updated = await config.update_search(
                self.search_id,
                term=self.search_term.value,
                group=self.group_name.value,
                channel_id=channel_id_val,
                filter=SearchFilter(type=filter_val, description=filter_desc,
                                    keyword=keyword_val if filter_val == "keyword_filter" else None)
            )

            if updated:
                embed = discord.Embed(
                    title="Search Updated Successfully",
                    color=discord.Color.green()
                )
                embed.add_field(name="ID", value=str(updated.id), inline=True)
                embed.add_field(name="Term", value=updated.term, inline=True)
                embed.add_field(name="Group", value=updated.group, inline=True)
                embed.add_field(name="Filter", value=filter_val, inline=True)
                if keyword_val and filter_val == "keyword_filter":
                    embed.add_field(name="Keyword", value=keyword_val, inline=True)
                await interaction.response.send_message(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(f"Search ID {self.search_id} not found", ephemeral=True)

        except Exception as e:
            await interaction.response.send_message(f"Error updating search: {e}", ephemeral=True)


# ==================== SLASH COMMANDS ====================

# Search command group
search_group = app_commands.Group(name="search", description="Manage Mercari search configurations")


@search_group.command(name="add", description="Add a new search term")
@app_commands.describe(
    term="Japanese search term to monitor",
    group="Group name for organizing searches",
    channel="Discord channel for notifications",
    filter_type="Filter to apply to results",
    keyword="Required for keyword_filter: keyword that must appear in title/description"
)
@app_commands.choices(filter_type=[
    app_commands.Choice(name="No Filter", value="no_filter"),
    app_commands.Choice(name="Brown Color", value="brown_color"),
    app_commands.Choice(name="Black Color", value="black_color"),
    app_commands.Choice(name="White Color", value="white_color"),
    app_commands.Choice(name="Pink Color", value="pink_color"),
    app_commands.Choice(name="Under $50 USD", value="under_50_usd"),
    app_commands.Choice(name="Keyword Filter", value="keyword_filter"),
])
async def search_add(interaction: discord.Interaction, term: str, group: str, channel: discord.TextChannel,
                     filter_type: app_commands.Choice[str] = None, keyword: str = None):
    # Defer immediately to prevent timeout (gives us 15 minutes)
    await interaction.response.defer(ephemeral=True)

    filter_val = filter_type.value if filter_type else "no_filter"

    if filter_val == "keyword_filter" and not keyword:
        await interaction.followup.send(
            "Error: `keyword` parameter is required when using `keyword_filter`. "
            "Please re-run the command with a keyword.",
            ephemeral=True
        )
        return

    try:
        search = await config.add_search(
            term=term,
            group=group,
            channel_id=channel.id,
            filter_type=filter_val,
            keyword=keyword if filter_val == "keyword_filter" else None
        )

        embed = discord.Embed(title="Search Added", color=discord.Color.green())
        embed.add_field(name="ID", value=str(search.id), inline=True)
        embed.add_field(name="Term", value=term, inline=True)
        embed.add_field(name="Group", value=group, inline=True)
        embed.add_field(name="Channel", value=channel.mention, inline=True)
        embed.add_field(name="Filter", value=filter_val, inline=True)
        if keyword and filter_val == "keyword_filter":
            embed.add_field(name="Keyword", value=keyword, inline=True)
        embed.set_footer(text="Monitor will pick up this search within 15-30 seconds")

        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Error adding search: {e}", ephemeral=True)


@search_group.command(name="list", description="List all searches")
@app_commands.describe(group="Filter by group name (optional)")
async def search_list(interaction: discord.Interaction, group: str = None):
    if group:
        searches = config.get_searches_by_group(group)
        title = f"Searches in '{group}'"
    else:
        searches = config.searches
        title = "All Searches"

    embed, total_pages = create_search_list_embed(searches, title=title)
    if total_pages > 1:
        view = SearchListView(searches, total_pages=total_pages)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


@search_list.autocomplete('group')
async def group_autocomplete(interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
    groups = config.get_all_groups()
    return [
        app_commands.Choice(name=g, value=g)
        for g in groups if current.lower() in g.lower()
    ][:25]


@search_group.command(name="edit", description="Edit an existing search")
@app_commands.describe(search_id="ID of the search to edit")
async def search_edit(interaction: discord.Interaction, search_id: int):
    search = config.get_search_by_id(search_id)
    if not search:
        await interaction.response.send_message(f"Search ID {search_id} not found", ephemeral=True)
        return

    await interaction.response.send_modal(EditSearchModal(search))


@search_group.command(name="delete", description="Delete a search")
@app_commands.describe(search_id="ID of the search to delete")
async def search_delete(interaction: discord.Interaction, search_id: int):
    search = config.get_search_by_id(search_id)
    if not search:
        await interaction.response.send_message(f"Search ID {search_id} not found", ephemeral=True)
        return

    embed = discord.Embed(
        title="Confirm Delete",
        description=f"Are you sure you want to delete this search?",
        color=discord.Color.red()
    )
    embed.add_field(name="ID", value=str(search.id), inline=True)
    embed.add_field(name="Term", value=search.term, inline=True)
    embed.add_field(name="Group", value=search.group, inline=True)

    view = ConfirmDeleteView(search_id)
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


@search_group.command(name="enable", description="Enable a disabled search")
@app_commands.describe(search_id="ID of the search to enable")
async def search_enable(interaction: discord.Interaction, search_id: int):
    search = await config.toggle_search(search_id, enabled=True)
    if search:
        await interaction.response.send_message(f"Search ID {search_id} enabled: `{search.term}`", ephemeral=True)
    else:
        await interaction.response.send_message(f"Search ID {search_id} not found", ephemeral=True)


@search_group.command(name="disable", description="Disable a search without deleting it")
@app_commands.describe(search_id="ID of the search to disable")
async def search_disable(interaction: discord.Interaction, search_id: int):
    search = await config.toggle_search(search_id, enabled=False)
    if search:
        await interaction.response.send_message(f"Search ID {search_id} disabled: `{search.term}`", ephemeral=True)
    else:
        await interaction.response.send_message(f"Search ID {search_id} not found", ephemeral=True)


@search_group.command(name="scope",
                      description="Restrict a search's keyword to a brand ID (stops all-brand floods)")
@app_commands.describe(
    search_id="ID of the search to scope",
    brand_id="Mercari brand ID to intersect the keyword with (e.g. 72 = Axes Femme)",
    enabled="True = only that brand's items match the keyword; False = turn scoping off",
)
async def search_scope(interaction: discord.Interaction, search_id: int,
                       brand_id: int, enabled: bool = True):
    search = config.get_search_by_id(search_id)
    if not search:
        await interaction.response.send_message(f"Search ID {search_id} not found", ephemeral=True)
        return
    updated = await config.update_search(search_id, brand_id=brand_id, scope_to_brand=enabled)
    if not updated:
        await interaction.response.send_message(f"Search ID {search_id} not found", ephemeral=True)
        return
    embed = discord.Embed(title="Search Scoped to Brand", color=discord.Color.green())
    embed.add_field(name="ID", value=str(updated.id), inline=True)
    embed.add_field(name="Term", value=updated.term or "(brand-only)", inline=True)
    embed.add_field(name="Brand ID", value=str(updated.brand_id), inline=True)
    embed.add_field(name="Scope to brand", value="ON" if updated.scope_to_brand else "OFF", inline=True)
    embed.set_footer(text="Monitor will pick up the change within 15-30 seconds")
    await interaction.response.send_message(embed=embed, ephemeral=True)


# Channel command group
channel_group = app_commands.Group(name="channel", description="Manage Discord notification channels")


@channel_group.command(name="list", description="List all notification channels by group")
async def channel_list(interaction: discord.Interaction):
    channels = config.channels

    if not channels:
        await interaction.response.send_message("No channels configured", ephemeral=True)
        return

    embed = discord.Embed(
        title="Configured Channels",
        color=discord.Color.blue()
    )

    for group, channel_id in sorted(channels.items()):
        # Count searches in this group
        group_searches = len(config.get_searches_by_group(group))
        channel_mention = f"<#{channel_id}>"
        embed.add_field(
            name=f"{group} ({group_searches} searches)",
            value=channel_mention,
            inline=False
        )

    embed.set_footer(text=f"Total: {len(channels)} channels")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@channel_group.command(name="test", description="Send a test message to a channel")
@app_commands.describe(group="Group name to test channel for")
async def channel_test(interaction: discord.Interaction, group: str):
    channel_id = config.channels.get(group)
    if not channel_id:
        await interaction.response.send_message(f"No channel found for group: {group}", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        target_channel = bot.get_channel(channel_id)
        if not target_channel:
            await interaction.followup.send(f"Could not find channel with ID {channel_id}", ephemeral=True)
            return

        embed_obj = discord.Embed(
            title="Channel Test",
            description=f"This is a test message for the **{group}** channel.",
            color=discord.Color.green()
        )
        embed_obj.set_footer(text="Mercari Monitor Bot")

        await target_channel.send(embed=embed_obj)
        await interaction.followup.send(f"Test message sent to <#{channel_id}>", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Error testing channel: {e}", ephemeral=True)


@channel_test.autocomplete('group')
async def channel_group_autocomplete(interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
    groups = list(config.channels.keys())
    return [
        app_commands.Choice(name=g, value=g)
        for g in groups if current.lower() in g.lower()
    ][:25]


# Status command
@bot.tree.command(name="status", description="Show monitor status and statistics")
async def status_command(interaction: discord.Interaction):
    stats = config.get_stats()

    embed = discord.Embed(
        title="Mercari Monitor Status",
        color=discord.Color.green()
    )

    embed.add_field(name="Total Searches", value=str(stats['total_searches']), inline=True)
    embed.add_field(name="Enabled", value=str(stats['enabled_searches']), inline=True)
    embed.add_field(name="Disabled", value=str(stats['disabled_searches']), inline=True)
    embed.add_field(name="Groups", value=str(stats['total_groups']), inline=True)
    embed.add_field(name="Channels", value=str(stats['total_channels']), inline=True)

    # Show top 5 groups by search count
    group_counts = {}
    for search in config.searches:
        if search.enabled:
            group_counts[search.group] = group_counts.get(search.group, 0) + 1

    if group_counts:
        top_groups = sorted(group_counts.items(), key=lambda x: x[1], reverse=True)[:5]
        groups_text = "\n".join([f"`{g}`: {c} searches" for g, c in top_groups])
        embed.add_field(name="Top Groups", value=groups_text, inline=False)

    embed.set_footer(text="Monitor checks config every 15 seconds")
    await interaction.response.send_message(embed=embed, ephemeral=True)


# Help command
@bot.tree.command(name="help", description="Show available commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="Mercari Monitor Bot - Help",
        description="Commands for managing Mercari search monitoring",
        color=discord.Color.blue()
    )

    embed.add_field(
        name="Search Commands",
        value="`/search add` - Add a new search term\n"
              "`/search list [group]` - List all searches\n"
              "`/search edit <id>` - Edit a search\n"
              "`/search delete <id>` - Delete a search\n"
              "`/search enable <id>` - Enable a search\n"
              "`/search disable <id>` - Disable a search",
        inline=False
    )

    embed.add_field(
        name="Channel Commands",
        value="`/channel list` - List all channels\n"
              "`/channel test <group>` - Test a channel",
        inline=False
    )

    embed.add_field(
        name="Other Commands",
        value="`/status` - Show monitor statistics\n"
              "`/help` - Show this help message",
        inline=False
    )

    embed.add_field(
        name="Available Filters",
        value="\n".join([f"`{k}` - {v}" for k, v in FILTER_TYPES.items()]),
        inline=False
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)


# Register command groups
bot.tree.add_command(search_group)
bot.tree.add_command(channel_group)


# ==================== BOT EVENTS ====================

@bot.event
async def on_ready():
    print(f'Bot logged in as {bot.user}')

    # Sync commands
    try:
        synced = await bot.tree.sync()
        print(f'Synced {len(synced)} global command(s)')
        # Global syncs can take up to ~1h to propagate to clients. Also sync to
        # the control channel's guild, which is INSTANT, so new commands (e.g.
        # /search scope) appear immediately instead of after the global cache
        # catches up. Derives the guild from CONTROL_CHANNEL_ID — no new config.
        if CONTROL_CHANNEL_ID:
            ch = bot.get_channel(CONTROL_CHANNEL_ID)
            guild = getattr(ch, "guild", None)
            if guild:
                bot.tree.copy_global_to(guild=guild)
                gsynced = await bot.tree.sync(guild=guild)
                print(f'Synced {len(gsynced)} command(s) to guild {guild.id} (instant)')
    except Exception as e:
        print(f'Error syncing commands: {e}')

    # Register persistent views
    bot.add_view(ControlPanelView())

    # Post/update control panel
    if CONTROL_CHANNEL_ID:
        await post_control_panel()

    print(f'Bot ready with {len(config.searches)} searches loaded')


async def post_control_panel():
    """Post or update the control panel message"""
    channel = bot.get_channel(CONTROL_CHANNEL_ID)
    if not channel:
        print(f'Control channel {CONTROL_CHANNEL_ID} not found')
        return

    # Find existing control panel
    existing_panel = None
    async for message in channel.history(limit=50):
        if message.author == bot.user and message.embeds:
            if message.embeds[0].title and "Control Panel" in message.embeds[0].title:
                existing_panel = message
                break

    embed = create_control_panel_embed()
    view = ControlPanelView()

    if existing_panel:
        await existing_panel.edit(embed=embed, view=view)
        print('Updated existing control panel')
    else:
        await channel.send(embed=embed, view=view)
        print('Posted new control panel')


# ==================== MAIN ====================

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        print("Error: MERCARI_BOT_TOKEN environment variable not set")
        print("Set it with: export MERCARI_BOT_TOKEN=your_token_here")
        sys.exit(1)

    print("Starting Mercari Monitor Bot...")
    print(f"Config file: {CONFIG_FILE}")
    print(f"Control channel: {CONTROL_CHANNEL_ID}")

    bot.run(DISCORD_TOKEN)
