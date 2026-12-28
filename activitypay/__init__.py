from .activitypay import ActivityPay


async def setup(bot):
    await bot.add_cog(ActivityPay(bot))