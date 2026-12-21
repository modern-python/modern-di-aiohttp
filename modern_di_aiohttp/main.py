"""modern-di integration for aiohttp."""

import functools
import inspect
import typing

import aiohttp.abc
from aiohttp import hdrs, web
from modern_di import Container, Scope, integrations, providers


T = typing.TypeVar("T")


# aiohttp exposes only `web.Request` at middleware entry (a WebSocket is an
# upgraded HTTP request), so both connection providers bind `web.Request`. The
# providers registry rejects two providers of the same type, so the websocket
# provider is reference-only (`bound_type=None`): not registered by type, but
# resolvable via `FromDI(aiohttp_websocket_provider)` from the SESSION container.
aiohttp_request_provider = providers.ContextProvider(scope=Scope.REQUEST, context_type=web.Request)
aiohttp_websocket_provider = providers.ContextProvider(scope=Scope.SESSION, context_type=web.Request, bound_type=None)
_CONNECTION_PROVIDERS = (aiohttp_request_provider, aiohttp_websocket_provider)

# Root container on the aiohttp application (typed key, aiohttp >= 3.9).
_DI_CONTAINER_APP_KEY: "web.AppKey[Container]" = web.AppKey("modern_di_container", Container)
# Per-connection child container, stashed on the request's dict interface.
_CONTAINER_REQUEST_KEY = (
    web.RequestKey("modern_di_child_container", Container)
    if hasattr(web, "RequestKey")
    else "modern_di_child_container"
)


def fetch_di_container(app: web.Application) -> Container:
    return app[_DI_CONTAINER_APP_KEY]


def fetch_request_container(request: web.Request) -> Container:
    """Return the per-connection child container the middleware built for this request."""
    try:
        return request[_CONTAINER_REQUEST_KEY]
    except KeyError:
        msg = (
            "No modern-di container found on the request. "
            "Call setup_di(app, container) so requests pass through the modern-di middleware "
            "before using @inject or fetch_request_container."
        )
        raise RuntimeError(msg) from None


async def _on_startup(app: web.Application) -> None:
    # Reopen so a second run of the same container (reload, test re-entry) does
    # not raise ContainerClosedError; reopening an open container is a no-op.
    fetch_di_container(app).open()


async def _on_cleanup(app: web.Application) -> None:
    await fetch_di_container(app).close_async()


@web.middleware
async def _di_middleware(
    request: web.Request,
    handler: typing.Callable[[web.Request], typing.Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    # `can_prepare` never raises and does not start the handshake; it only checks
    # whether the request is a valid WebSocket upgrade. Both connection providers
    # bind `web.Request`, so `integrations.classify_connection`'s isinstance
    # dispatch can't tell them apart — this probe is what picks the provider;
    # `integrations.bind` only derives the scope+context once it's picked.
    is_websocket = hdrs.UPGRADE in request.headers and web.WebSocketResponse().can_prepare(request).ok
    provider = aiohttp_websocket_provider if is_websocket else aiohttp_request_provider
    match = integrations.bind(provider, request)
    async with fetch_di_container(request.app).build_child_container(
        scope=match.scope, context=match.context
    ) as child_container:
        outer_container = request.get(_CONTAINER_REQUEST_KEY)
        request[_CONTAINER_REQUEST_KEY] = child_container
        try:
            return await handler(request)
        finally:
            # The container's context holds this request, so leaving the entry behind closes a
            # cycle and the request could only be reclaimed by the GC.
            if outer_container is None:
                del request[_CONTAINER_REQUEST_KEY]
            else:
                request[_CONTAINER_REQUEST_KEY] = outer_container


def setup_di(app: web.Application, container: Container, *, manage_lifespan: bool = True) -> Container:
    app[_DI_CONTAINER_APP_KEY] = container
    container.add_providers(*_CONNECTION_PROVIDERS)
    if manage_lifespan:
        app.on_startup.append(_on_startup)
        app.on_cleanup.append(_on_cleanup)
    app.middlewares.append(_di_middleware)
    return container


FromDI = integrations.from_di


def _find_request(handler_name: str, args: tuple[typing.Any, ...]) -> web.Request:
    for arg in args:
        if isinstance(arg, web.Request):
            return arg
        if isinstance(arg, aiohttp.abc.AbstractView):
            return arg.request
    msg = f"@inject requires {handler_name} to receive a web.Request or a web.View as a positional argument."
    raise TypeError(msg)


def inject(func: typing.Callable[..., T]) -> typing.Callable[..., T]:
    markers = integrations.parse_markers(func)
    handler_name = getattr(func, "__qualname__", repr(func))

    def resolve(args: tuple[typing.Any, ...]) -> dict[str, typing.Any]:
        child_container = fetch_request_container(_find_request(handler_name, args))
        return integrations.resolve_markers(child_container, markers)

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:  # noqa: ANN401
            return await func(*args, **kwargs, **resolve(args))

        return typing.cast(typing.Callable[..., T], async_wrapper)

    @functools.wraps(func)
    def wrapper(*args: typing.Any, **kwargs: typing.Any) -> T:  # noqa: ANN401
        return func(*args, **kwargs, **resolve(args))

    return wrapper
