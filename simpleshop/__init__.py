from .simpleshop import SimpleShop


async def setup(bot):
    await bot.add_cog(SimpleShop(bot))