/**
 * The payment page of an order: a CoDi QR code, a request to the buyer's phone or a payment
 * link, a countdown, and a look at the charge every few seconds until it is paid or expires.
 *
 * It talks only to the store's own REST routes, with the order key. Everything is built
 * with DOM nodes and text: nothing that comes from the network is ever parsed as HTML.
 */
( function () {
	'use strict';

	var root = document.getElementById( 'cobro-inmediato-payment-app' );
	var config = null;
	try {
		// What the store printed for this page: where to ask, the order key and the texts.
		config = JSON.parse( ( root && root.getAttribute( 'data-config' ) ) || 'null' );
	} catch ( error ) {
		config = null;
	}
	if ( ! config || ! Array.isArray( config.methods ) || ! window.fetch || ! window.qrcode ) {
		return;
	}

	var text = config.i18n || {};
	var OPEN = { none: true, pending: true, failed: true };
	var state = {
		view: null, // The charge as the store last showed it.
		tab: null, // The method the buyer is looking at.
		busy: false, // A choice is on its way to the store.
		error: '', // What to tell the buyer about the last thing that failed.
		askPhone: false, // Show the phone form even if a request was already sent.
		phone: null, // What the buyer typed in the phone form, kept across redraws.
		deadline: 0, // When the charge runs out, by this page's own clock.
	};
	var pollTimer = 0;
	var clockNode = null;
	var drawn = '';
	var drawnAtZero = false;
	var leaving = false;

	// --- Small helpers --------------------------------------------------------

	function el( tag, className, content ) {
		var node = document.createElement( tag );
		if ( className ) {
			node.className = className;
		}
		if ( typeof content === 'string' ) {
			node.textContent = content;
		}
		return node;
	}

	function fill( template, value ) {
		return String( template || '' ).replace( '%s', value );
	}

	function now() {
		return window.performance && window.performance.now ? window.performance.now() : Date.now();
	}

	function secondsLeft() {
		return Math.max( 0, Math.ceil( ( state.deadline - now() ) / 1000 ) );
	}

	function clock( seconds ) {
		var minutes = Math.floor( seconds / 60 );
		var rest = seconds % 60;
		return minutes + ':' + ( rest < 10 ? '0' : '' ) + rest;
	}

	function isOpen() {
		return ! state.view || OPEN[ state.view.status ] === true;
	}

	// --- Talking to the store -------------------------------------------------

	function ask( url, body ) {
		var options = {
			method: body ? 'POST' : 'GET',
			headers: { Accept: 'application/json' },
			credentials: 'same-origin',
			cache: 'no-store',
		};
		if ( body ) {
			options.headers[ 'Content-Type' ] = 'application/json';
			options.body = JSON.stringify( body );
		}
		return window.fetch( url, options ).then( function ( response ) {
			return response
				.json()
				.catch( function () {
					return null;
				} )
				.then( function ( data ) {
					return { ok: response.ok, data: data || {} };
				} );
		} );
	}

	function messageFor( answer ) {
		var code = String( ( answer.data && answer.data.code ) || '' ).replace( 'cobro_inmediato_', '' );
		var wait = answer.data && answer.data.data && answer.data.data.retry_after;
		switch ( code ) {
			case 'invalid_phone':
				return text.invalidPhone;
			case 'push_pending':
				return fill( text.pushPending, Math.max( 1, Math.ceil( ( Number( wait ) || 60 ) / 60 ) ) );
			case 'too_many_attempts':
				return text.tooManyAttempts;
			case 'charge_in_progress':
			case 'charge_changed':
				return text.inProgress;
			case 'try_again':
				return text.tryAgain;
			default:
				return text.unavailable;
		}
	}

	function take( view ) {
		state.view = view;
		if ( typeof view.expires_in === 'number' ) {
			state.deadline = now() + view.expires_in * 1000;
		}
		if ( view.method && ( ! state.tab || view.status === 'pending' ) && ! state.askPhone ) {
			state.tab = view.method;
		}
		if ( ! state.tab ) {
			state.tab = config.methods[ 0 ];
		}
		if ( view.status === 'paid' && view.redirect && ! leaving ) {
			leaving = true;
			window.setTimeout( function () {
				window.location.assign( view.redirect );
			}, 1500 );
		}
	}

	function poll() {
		window.clearTimeout( pollTimer );
		if ( ! isOpen() || document.hidden ) {
			return;
		}
		ask( config.chargeUrl )
			.then( function ( answer ) {
				if ( answer.ok ) {
					take( answer.data );
					if ( ! state.busy ) {
						state.error = state.error === text.tryAgain ? '' : state.error;
					}
				} else if ( ! state.view ) {
					state.error = messageFor( answer );
				}
			} )
			.catch( function () {
				if ( ! state.view ) {
					state.error = text.tryAgain;
				}
			} )
			.then( function () {
				draw();
				if ( isOpen() ) {
					pollTimer = window.setTimeout( poll, ( config.pollSeconds || 3 ) * 1000 );
				}
			} );
	}

	function choose( method, phone ) {
		if ( state.busy ) {
			return;
		}
		var body = { key: config.orderKey, method: method };
		if ( method === 'push' ) {
			body.phone = phone;
		}
		state.busy = true;
		state.error = '';
		draw();
		ask( config.methodUrl, body )
			.then( function ( answer ) {
				if ( answer.ok ) {
					state.askPhone = false;
					state.tab = method;
					take( answer.data );
				} else {
					state.error = messageFor( answer );
				}
			} )
			.catch( function () {
				state.error = text.tryAgain;
			} )
			.then( function () {
				state.busy = false;
				if ( state.error && method !== 'push' && state.view && state.view.method ) {
					// Nothing changed: go back to the way of paying that is still on.
					state.tab = state.view.method;
				}
				draw();
				poll();
			} );
	}

	// --- Drawing --------------------------------------------------------------

	function qrImage( content ) {
		var make = window.qrcode;
		var encode = make.stringToBytes;
		var code;
		try {
			// The text is UTF-8 for the banking apps, whatever the library defaults to.
			make.stringToBytes = make.stringToBytesFuncs[ 'UTF-8' ] || encode;
			code = make( 0, 'M' );
			code.addData( content, 'Byte' );
			code.make();
		} finally {
			make.stringToBytes = encode;
		}

		var count = code.getModuleCount();
		var quiet = 4;
		var size = count + quiet * 2;
		var path = '';
		for ( var row = 0; row < count; row++ ) {
			for ( var column = 0; column < count; column++ ) {
				if ( code.isDark( row, column ) ) {
					path += 'M' + ( column + quiet ) + ' ' + ( row + quiet ) + 'h1v1h-1z';
				}
			}
		}

		var namespace = 'http://www.w3.org/2000/svg';
		var svg = document.createElementNS( namespace, 'svg' );
		svg.setAttribute( 'viewBox', '0 0 ' + size + ' ' + size );
		svg.setAttribute( 'role', 'img' );
		svg.setAttribute( 'aria-label', text.qrAlt || '' );
		svg.setAttribute( 'shape-rendering', 'crispEdges' );
		svg.setAttribute( 'class', 'cobro-inmediato-payment__qr' );
		var background = document.createElementNS( namespace, 'rect' );
		background.setAttribute( 'width', String( size ) );
		background.setAttribute( 'height', String( size ) );
		background.setAttribute( 'fill', '#fff' );
		var modules = document.createElementNS( namespace, 'path' );
		modules.setAttribute( 'd', path );
		modules.setAttribute( 'fill', '#000' );
		svg.appendChild( background );
		svg.appendChild( modules );
		return svg;
	}

	function tabs() {
		var labels = { qr: text.methodQr, push: text.methodPush, link: text.methodLink };
		var list = el( 'div', 'cobro-inmediato-payment__methods' );
		list.setAttribute( 'role', 'group' );
		list.setAttribute( 'aria-label', text.methodsLabel || '' );
		config.methods.forEach( function ( method ) {
			var button = el( 'button', 'cobro-inmediato-payment__method', labels[ method ] );
			button.type = 'button';
			button.disabled = state.busy;
			button.setAttribute( 'aria-pressed', state.tab === method ? 'true' : 'false' );
			button.addEventListener( 'click', function () {
				state.error = '';
				state.tab = method;
				state.askPhone = method === 'push' && ! ( state.view.method === 'push' && state.view.push_sent );
				if ( method === 'push' ) {
					draw();
				} else if ( ! ( state.view.method === method && hasInstrument() ) ) {
					choose( method );
				} else {
					draw();
				}
			} );
			list.appendChild( button );
		} );
		return list;
	}

	function hasInstrument() {
		var view = state.view;
		return view.status === 'pending' && Boolean( view.qr_string || view.payment_link_url || view.push_sent );
	}

	function phoneForm() {
		var form = el( 'form', 'cobro-inmediato-payment__phone' );
		var label = el( 'label', '', text.pushPhone );
		var input = el( 'input' );
		input.type = 'tel';
		input.id = 'cobro-inmediato-phone';
		input.name = 'cobro-inmediato-phone';
		input.inputMode = 'numeric';
		input.autocomplete = 'tel-national';
		input.maxLength = 16;
		input.required = true;
		input.value = state.phone === null ? config.phone || '' : state.phone;
		input.disabled = state.busy;
		input.addEventListener( 'input', function () {
			state.phone = input.value;
		} );
		label.htmlFor = input.id;
		var send = el( 'button', 'button alt cobro-inmediato-payment__send', text.pushSend );
		send.type = 'submit';
		send.disabled = state.busy;
		form.appendChild( el( 'p', 'cobro-inmediato-payment__help', text.pushHelp ) );
		form.appendChild( label );
		form.appendChild( input );
		form.appendChild( send );
		form.addEventListener( 'submit', function ( event ) {
			event.preventDefault();
			var digits = input.value.replace( /[\s().+-]/g, '' );
			if ( digits.length === 12 && digits.indexOf( '52' ) === 0 ) {
				digits = digits.slice( 2 );
			}
			if ( ! /^[0-9]{10}$/.test( digits ) ) {
				state.error = text.invalidPhone;
				draw();
				return;
			}
			state.phone = input.value;
			choose( 'push', digits );
		} );
		return form;
	}

	function panel() {
		var view = state.view;
		var box = el( 'div', 'cobro-inmediato-payment__panel' );
		var shown = view.status === 'pending' && view.method === state.tab && ! state.askPhone;

		if ( state.tab === 'qr' && shown && view.qr_string ) {
			box.appendChild( el( 'h3', '', text.qrTitle ) );
			box.appendChild( qrImage( view.qr_string ) );
			var steps = el( 'ol', 'cobro-inmediato-payment__steps' );
			[ text.qrStep1, text.qrStep2, text.qrStep3 ].forEach( function ( step ) {
				steps.appendChild( el( 'li', '', step ) );
			} );
			box.appendChild( steps );
			if ( config.methods.indexOf( 'push' ) !== -1 && window.matchMedia && window.matchMedia( '(max-width: 600px)' ).matches ) {
				box.appendChild( el( 'p', 'cobro-inmediato-payment__help', text.qrOnPhone ) );
			}
		} else if ( state.tab === 'push' && shown && view.push_sent ) {
			box.appendChild( el( 'h3', '', text.pushTitle ) );
			box.appendChild( el( 'p', '', fill( text.pushSent, view.phone_last4 || '' ) ) );
			var other = el( 'button', 'cobro-inmediato-payment__link-button', text.pushOther );
			other.type = 'button';
			other.addEventListener( 'click', function () {
				state.askPhone = true;
				state.error = '';
				draw();
			} );
			box.appendChild( other );
		} else if ( state.tab === 'push' ) {
			box.appendChild( el( 'h3', '', text.pushTitle ) );
			box.appendChild( phoneForm() );
		} else if ( state.tab === 'link' && shown && view.payment_link_url ) {
			box.appendChild( el( 'h3', '', text.linkTitle ) );
			var link = el( 'a', 'button alt cobro-inmediato-payment__send', text.linkOpen );
			// Only ever an https address: the store checks it, and so does this page.
			link.href = /^https:\/\//.test( view.payment_link_url ) ? view.payment_link_url : '#';
			link.target = '_blank';
			link.rel = 'noopener noreferrer';
			box.appendChild( link );
			box.appendChild( el( 'p', 'cobro-inmediato-payment__help', text.linkHelp ) );
		} else if ( state.busy ) {
			box.appendChild( el( 'p', 'cobro-inmediato-payment__status', text.working ) );
		} else if ( view.failure ) {
			var rejected = view.failure.method === 'push' && view.failure.code === 'pey_rejected';
			box.appendChild( el( 'p', 'cobro-inmediato-payment__status', rejected ? text.failedPhone : text.failed ) );
		} else if ( view.status === 'pending' && state.deadline && secondsLeft() === 0 ) {
			box.appendChild( el( 'p', 'cobro-inmediato-payment__status', text.checking ) );
		} else {
			box.appendChild( el( 'p', 'cobro-inmediato-payment__status', text.choose ) );
		}
		return box;
	}

	function ending() {
		var view = state.view;
		var box = el( 'div', 'cobro-inmediato-payment__panel cobro-inmediato-payment__panel--' + view.status );
		if ( view.status === 'paid' ) {
			box.appendChild( el( 'p', 'cobro-inmediato-payment__status', text.paid ) );
		} else if ( view.status === 'expired' ) {
			box.appendChild( el( 'p', 'cobro-inmediato-payment__status', text.expired ) );
			var again = el( 'a', 'button alt', text.expiredAction );
			again.href = config.checkoutUrl;
			box.appendChild( again );
		} else {
			box.appendChild( el( 'p', 'cobro-inmediato-payment__status', text.mismatch ) );
		}
		return box;
	}

	function tick() {
		if ( ! clockNode ) {
			return;
		}
		var left = secondsLeft();
		clockNode.textContent = left > 0 ? fill( text.timeLeft, clock( left ) ) : text.checking;
		if ( left === 0 && ! drawnAtZero ) {
			draw();
		}
	}

	function draw() {
		// The same picture is not drawn twice: it would take the focus out of the phone field.
		var signature = JSON.stringify( {
			view: state.view && {
				status: state.view.status,
				method: state.view.method,
				qr: state.view.qr_string,
				link: state.view.payment_link_url,
				push: state.view.push_sent,
				last4: state.view.phone_last4,
				failure: state.view.failure,
			},
			tab: state.tab,
			busy: state.busy,
			error: state.error,
			askPhone: state.askPhone,
			zero: Boolean( state.deadline ) && secondsLeft() === 0,
		} );
		if ( signature === drawn ) {
			return;
		}
		drawn = signature;
		drawnAtZero = Boolean( state.deadline ) && secondsLeft() === 0;

		while ( root.firstChild ) {
			root.removeChild( root.firstChild );
		}
		clockNode = null;
		root.setAttribute( 'aria-busy', state.busy ? 'true' : 'false' );

		if ( ! state.view ) {
			root.appendChild( el( 'p', 'cobro-inmediato-payment__status', state.error || text.loading ) );
			return;
		}
		if ( ! isOpen() ) {
			root.appendChild( ending() );
			return;
		}

		root.appendChild( el( 'p', 'cobro-inmediato-payment__label', text.methodsLabel ) );
		root.appendChild( tabs() );
		var live = el( 'div', 'cobro-inmediato-payment__live' );
		live.setAttribute( 'aria-live', 'polite' );
		live.appendChild( panel() );
		if ( state.error ) {
			var problem = el( 'p', 'cobro-inmediato-payment__error', state.error );
			problem.setAttribute( 'role', 'alert' );
			live.appendChild( problem );
		}
		root.appendChild( live );
		if ( hasInstrument() ) {
			clockNode = el( 'p', 'cobro-inmediato-payment__clock' );
			root.appendChild( clockNode );
			tick();
		}
	}

	// --- Start ----------------------------------------------------------------

	document.addEventListener( 'visibilitychange', function () {
		if ( ! document.hidden ) {
			poll();
		}
	} );
	window.setInterval( tick, 1000 );
	draw();
	poll();
} )();
