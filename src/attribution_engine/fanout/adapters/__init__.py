"""network adapters: deterministic mapping from conversion to a network payload

an adapter is the only network-specific code in fan-out. it is stateless it just renders the shape and nothing else
the same frozen conversion must always render the same body. that makes the dlq self-healing

a worker serves one network and builds exactly one adapter for the network it was configured with
the name -> adapter type map below is the factory

a network with no adapter is a misconfiguration that fails at startup

"""

from ...messaging.adnetwork.schemas import Network
from .base import BaseAdapter, ConversionDTO
from .google import GoogleAdapter
from .meta import MetaAdapter
from .tiktok import TikTokAdapter

# adapters are stateless, so one shared instance each is enough; keyed by each adapter's own network.
_ADAPTERS: dict[Network, BaseAdapter[ConversionDTO]] = {
    adapter.network: adapter for adapter in (MetaAdapter(), TikTokAdapter(), GoogleAdapter())
}


def get_adapter(network: Network) -> BaseAdapter[ConversionDTO]:
    """
    the adapter for one network. raises if none is registered
    """
    try:
        return _ADAPTERS[network]
    except KeyError:
        raise LookupError(f"no adapter registered for network={network!r}; add one under fanout/adapters") from None


__all__ = ["BaseAdapter", "ConversionDTO", "get_adapter"]
