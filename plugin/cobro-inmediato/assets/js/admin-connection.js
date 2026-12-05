/**
 * The connection page of Cobro Inmediato, in the WordPress admin.
 *
 * It works out the Pey webhook URL from the backend URL and the onboarding code while the
 * administrator types, so that they can save it in the Pey portal before anything is sent:
 * the URL is the backend's address, a fixed path and the part of the code before the dot.
 * Nothing typed here leaves the page until the form is submitted. The store checks every
 * value again when it is.
 */
( function () {
	'use strict';

	var CODE = /^(st_[0-9a-f]{24})\.[A-Za-z0-9_-]{43}$/;

	/**
	 * The backend's address reduced to its origin, or null when it is not one the store
	 * would accept: https (http on a development site only), a host and nothing else.
	 */
	function originOf( text, allowHttp ) {
		var url;
		try {
			url = new URL( text.trim() );
		} catch ( error ) {
			return null;
		}
		if ( url.protocol !== 'https:' && ! ( allowHttp && url.protocol === 'http:' ) ) {
			return null;
		}
		if ( url.username || url.password || url.search || url.hash || ( url.pathname !== '/' && url.pathname !== '' ) ) {
			return null;
		}
		if ( ! /^[a-z0-9.-]{1,253}$/.test( url.hostname ) ) {
			return null;
		}
		return url.protocol + '//' + url.host;
	}

	function watchWebhook( box ) {
		var form = box.closest( 'form' );
		if ( ! form ) {
			return;
		}
		var backend = form.querySelector( 'input[name="backend_url"]' );
		var code = form.querySelector( 'input[name="onboarding_code"]' );
		var output = box.querySelector( '.cobro-inmediato-webhook-url' );
		var copy = box.querySelector( '[data-cobro-copy]' );
		if ( ! backend || ! code || ! output ) {
			return;
		}

		function update() {
			var origin = originOf( backend.value, box.getAttribute( 'data-allow-http' ) === '1' );
			var match = CODE.exec( code.value.trim() );
			var known = origin !== null && match !== null;
			output.textContent = known ? origin + '/v1/pey/webhooks/' + match[ 1 ] : box.getAttribute( 'data-empty' );
			box.classList.toggle( 'is-known', known );
			if ( copy ) {
				copy.disabled = ! known;
			}
		}

		backend.addEventListener( 'input', update );
		code.addEventListener( 'input', update );
		update();
	}

	function copyFrom( button ) {
		var target = document.getElementById( button.getAttribute( 'data-cobro-copy' ) );
		if ( ! target ) {
			return;
		}
		var label = button.textContent;

		function done() {
			button.textContent = button.getAttribute( 'data-copied' ) || label;
			window.setTimeout( function () {
				button.textContent = label;
			}, 2000 );
		}

		function select() {
			var range = document.createRange();
			range.selectNodeContents( target );
			var selection = window.getSelection();
			selection.removeAllRanges();
			selection.addRange( range );
		}

		// The clipboard needs https or localhost. Elsewhere the text is selected, ready for Ctrl+C.
		if ( navigator.clipboard && navigator.clipboard.writeText ) {
			navigator.clipboard.writeText( target.textContent ).then( done, select );
		} else {
			select();
		}
	}

	document.addEventListener( 'DOMContentLoaded', function () {
		document.querySelectorAll( '[data-cobro-webhook]' ).forEach( watchWebhook );

		document.querySelectorAll( '[data-cobro-copy]' ).forEach( function ( button ) {
			button.addEventListener( 'click', function () {
				copyFrom( button );
			} );
		} );

		document.querySelectorAll( 'form[data-cobro-confirm]' ).forEach( function ( form ) {
			form.addEventListener( 'submit', function ( event ) {
				if ( ! window.confirm( form.getAttribute( 'data-cobro-confirm' ) ) ) {
					event.preventDefault();
				}
			} );
		} );
	} );
} )();
