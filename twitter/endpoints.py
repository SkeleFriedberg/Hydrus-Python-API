from flask import Flask, request, current_app
from cachetools import TTLCache
import requests
from .constants import *
from .queries import *
import urllib.parse
import json
import sqlite3

def _execute(con, *query):
    cur = con.execute(*query)
    cur.close()

def _fetch_one(con, *query):
    cur = con.execute(*query)
    row = cur.fetchone()
    cur.close()
    return row

def _fetch_all(con, *query):
    cur = con.execute(*query)
    rows = cur.fetchall()
    cur.close()
    return rows

def setup():
    con = current_app.connect()
    con.executescript(create_tables).close()
    row_count = _fetch_one(con, select_account_count)
    if(row_count["count"] == 0):
        print("No twitter accounts, so not hosting /twitter/*")
        return
    current_app.add_url_rule("/twitter/media", view_func=twitter_media)
    current_app.add_url_rule("/twitter/tweet", view_func=twitter_tweet)
    state = {
        "timeout": TTLCache(maxsize=100, ttl=300),
        "cache": TTLCache(maxsize=2000, ttl=900),
        "recache": {}
    }
    current_app.state["twitter"] = state

def _request(path, params, account):
    try:
        response = requests.get(
            f"https://x.com/i/api/graphql/{path}",
            params=params,
            cookies={
                "auth_token": account["auth_token"],
                "ct0": account["csrf_token"]
            },
            headers={
                "authorization": account["bearer_token"],
                "x-csrf-token": account["csrf_token"],
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            }
        )
        if response.ok:
            return response.json(), None
        else:
            return response.json(), response.status_code
    except Exception as e:
        return response.request.url, 500

def _get_visibility(result):
    blocked = "blocked_by" in result["legacy"] or ("smart_blocked_by" in result and result["smart_blocked_by"])
    protected = "protected" in result["legacy"]
    following = "following" in result["legacy"]
    return {
        "blocked_by": blocked,
        "protected": protected,
        "following": following,
        "visible": not blocked and (following or not protected)
    }

def _update_visibility(visibility, con, account_id, user_id):
    if visibility["blocked_by"]:
        _execute(con, insert_blocks, (account_id, user_id))
    else:
        _execute(con, delete_blocks, (account_id, user_id))
    if visibility["protected"]:
        _execute(con, insert_privates, (user_id,))
    else:
        _execute(con, delete_privates, (user_id,))
    if visibility["following"]:
        _execute(con, insert_follows, (account_id, user_id))
    else:
        _execute(con, delete_follows, (account_id, user_id))    

def _request_visibility(con, account, user_id):
    response, error = _request(
        f"{user_by_rest_id_query_id}/UserByRestId",
        urllib.parse.urlencode({
            "variables": json.dumps(
                user_by_rest_id_variables |
                {"userId": user_id}
            ),
            "features" : json.dumps(user_by_rest_id_features)
        }),
        account
    )
    if error is None:
        if not response["data"]["user"]: 
            return None, "user does not exist"
        visibility = _get_visibility(response["data"]["user"]["result"])
        _update_visibility(visibility, con, account["account_id"], user_id)
        return visibility, None
    else:
        if error == 429:
            current_app.state["twitter"]["timeout"][account["account_id"]] = True
        return response, error

def _get_tweet_from_item(item):
    if "result" not in item["item"]["itemContent"]["tweet_results"]: return None
    tweet = item["item"]["itemContent"]["tweet_results"]["result"]
    match tweet["__typename"]:
        case "Tweet":
            pass
        case "TweetWithVisibilityResults":
            tweet = tweet["tweet"]
        case "TweetUnavailable":
            current_app.log(f"error reading unavailable tweet at user id {user_id} and cursor {request.args['cursor']}")
            current_app.log(json.dumps(tweet))
            return None
        case "TweetTombstone":
            current_app.log(f"error reading circle tweet at user id {user_id} and cursor {request.args['cursor']}")
            current_app.log(json.dumps(tweet))
            return None
        case _:
            current_app.log(f"Unexpected json structure in response at user id {user_id} and cursor {request.args['cursor']}")
            current_app.log(json.dumps(tweet))
            return None
    return tweet

def _request_media(con, account, user_id, cursor, username=None):
    if account["account_id"] in current_app.state["twitter"]["timeout"]: return None, 429
    response, error = _request(
        f"{user_media_query_id}/UserMedia",
        urllib.parse.urlencode({
            "variables": json.dumps(
                user_media_variables |
                {"userId": user_id} |
                ({"cursor": cursor} if cursor is not None else {})
            ),
            "features" : json.dumps(user_media_features)
        }),
        account
    )
    if error is None:
        if "debug" in request.args: return {"api response": response, "user_id": user_id}, None
        if not response["data"]: return {"note": "user not found"}, 404
        if not response["data"]["user"]: #blocked or privated; recheck visibility
            visibility, error = _request_visibility(con, account, user_id)
            if error is None:
                if visibility["visible"]:
                    #as far as I know this only happens if the account is just empty - just return nothing & log the occurrence
                    current_app.log(f"visibility returned unexpected result for account id {account['account_id']} and user id {user_id}")
                    return {}, None
                else:
                    return None, "invisible"
            else:
                return response, error
        if response["data"]["user"]["result"]["__typename"] == "UserUnavailable":
            return None, "UserUnavailable"
        instructions = response["data"]["user"]["result"]["timeline"]["timeline"]["instructions"]
        entries = next(instruction["entries"] for instruction in instructions if instruction["type"] == "TimelineAddEntries")
        bottom_cursor = next(entry for entry in entries if entry["content"]["__typename"] == "TimelineTimelineCursor" and entry["content"]["cursorType"] == "Bottom")["content"]["value"]
        items = next((instruction["moduleItems"] for instruction in instructions if instruction["type"] == "TimelineAddToModule"),
            next((entry["content"]["items"] for entry in entries if entry["content"]["__typename"] == "TimelineTimelineModule"),
            []))
        tweets = list((_get_tweet_from_item(item) for item in items))
        if any(tweets):
            visibility = next((_get_visibility(tweet["core"]["user_results"]["result"]) for tweet in tweets if tweet is not None))
            tweet_ids = []
            for tweet in tweets:
                if tweet is None: continue
                tweet_id = tweet["rest_id"]
                if visibility["protected"]:
                    current_app.state["twitter"]["cache"][tweet_id] = tweet
                    current_app.state["twitter"]["recache"][tweet_id] = (account, request.args["cursor"] if "cursor" in request.args else None)
                tweet_ids.append(tweet_id)
            return {
                "tweet_ids": tweet_ids,
                "next_page": f"media?username={username}&cursor={bottom_cursor}",
                "protected": visibility["protected"]
            }, None
        else:
            return {
                "tweet_ids": [],
                "next_page": f"media?username={username}",
                "protected": "unclear"
            }, None
    else:
        if error == 429:
            current_app.state["twitter"]["timeout"][account["account_id"]] = True
        return response, error

def twitter_media():
    with current_app.connect() as con:
        username = request.args["username"]
        cursor = request.args["cursor"] if "cursor" in request.args else None
        user_id = None

        #get rest id for username
        res = _fetch_one(con, select_user_id, (username,))
        if res is None:
            accounts = _fetch_all(con, select_all_accounts)
            for account in accounts:
                if account["account_id"] in current_app.state["twitter"]["timeout"]: continue
                response, error = _request(
                    f"{user_by_screen_name_query_id}/UserByScreenName",
                    urllib.parse.urlencode({
                        "variables": json.dumps(
                            user_by_screen_name_variables |
                            {"screen_name": username}
                        ),
                        "features" : json.dumps(user_by_screen_name_features)
                        }),
                    account
                )
                if error is None:
                    if not response["data"]: return {"note": "user not found"}, 404
                    match response["data"]["user"]["result"]["__typename"]:
                        case "User":
                            user_id = response["data"]["user"]["result"]["rest_id"]
                            _execute(con, insert_user_id, (username, user_id))
                            visibility = _get_visibility(response["data"]["user"]["result"])
                            _update_visibility(visibility, con, account["account_id"], user_id)
                            break
                        case "UserUnavailable":
                            return {
                                "error code": str(error),
                                "note": "UserUnavailable error on rest_id fetch for timeline",
                                "error": str(response),
                                "account": {key: account[key] for key in account.keys()}
                            }
                        case _:
                            current_app.log(f"Unexpected structure {response['data']['user']['result']['__typename']} in UserByScreenName response for user {username}")
                elif error == 429:
                    current_app.state["twitter"]["timeout"][account["account_id"]] = True
                    continue
                else:
                    return {
                        "error code": str(error),
                        "note": "other error on rest_id fetch for timeline",
                        "error": str(response),
                        "account": {key: account[key] for key in account.keys()}
                    }, error
        else:
            user_id = res["user_id"]

        #get valid accounts for user & attempt to query
        accounts = _fetch_all(con, select_accounts_for_creator, (user_id,))
        valid_accounts = [account for account in accounts if account["validity"]]
        for account in valid_accounts:
            response, error = _request_media(con, account, user_id, cursor, username=username)
            if error is None:
                return response | {"user_id": user_id}
            else:
                match error:
                    case 429:
                        continue
                    case "invisible":
                        continue
                    case "UserUnavailable":#definitely at least happens for suspended accounts (e.g. thanuki)
                        return {
                            "error code": str(error),
                            "note": "UserUnavailable error on timeline fetch w/ known account",
                            "error": str(response),
                            "account": {key: account[key] for key in account.keys()}
                        }, 200
                    case _:#at least happens for accounts that don't exist (e.g. ic0nmon)
                        current_app.log(f"{error} at {username}, {request.args['cursor'] if 'cursor' in request.args else '(no cursor)'}")
                        return {
                            "error code": str(error),
                            "note": "other error on timeline fetch w/ known account",
                            "error": str(response),
                            "account": {key: account[key] for key in account.keys()}
                        }, 200
        
        current_app.log(f"accounts for {user_id} blocked!")

        #the account we thought was valid is no longer valid, recheck all other accounts before giving up
        other_accounts = [account for account in accounts if not account["validity"]]
        for account in other_accounts:
            visibility, error = _request_visibility(con, account, user_id)
            if error is None:
                if visibility["visible"]:
                    response, error = _request_media(con, account, user_id, cursor, username=username)
                    if error is None:
                        return response | {"user_id": user_id}
                    else:
                        match error:
                            case 429:
                                continue
                            case "invisible":
                                continue
                            case "UserUnavailable":
                                return {
                                    "error code": str(error),
                                    "note": "UserUnavailable error on timeline trying all accounts",
                                    "error": str(response),
                                    "account": {key: account[key] for key in account.keys()}
                                }, error
                            case _:
                                current_app.log(f"{error} at {username}, {request.args['cursor'] if 'cursor' in request.args else '(no cursor)'}")
                                return {
                                    "error code": str(error),
                                    "note": "other error on timeline fetch trying all accounts",
                                    "error": str(response),
                                    "account": {key: account[key] for key in account.keys()}
                                }, error
            else:
                current_app.log(f"{error} at {username}, {request.args['cursor'] if 'cursor' in request.args else '(no cursor)'}")
                continue
        current_app.log(f"no accounts for {user_id} were successful!")

        return {"note": "account blocked or protected"}

def _request_tweet(con, account, tweet_id):
    response, error = _request(
        f"{tweet_query_id}/TweetResultByRestId",
        urllib.parse.urlencode({
            "variables": json.dumps(
                tweet_variables |
                {"tweetId": tweet_id}
            ),
            "features" : json.dumps(tweet_features)#fieldtoggles maybe worth worrying about, but seem to be optional
        }),
        account
    )
    if error is None:
        if "debug" in request.args: return response, error
        match response["data"]["tweetResult"]["result"]["__typename"]:
            case "Tweet": return response["data"]["tweetResult"]["result"], error
            case "TweetWithVisibilityResults": return response["data"]["tweetResult"]["result"]["tweet"], error
            case "TweetUnavailable":
                _request_visibility(con, account, user_id)
                current_app.log(f"error reading protected tweet: {tweet_id}")
                return {"note": response["data"]["tweetResult"]["result"]["reason"]}, "invisible"
            case _:
                current_app.log("Unexpected json structure in response!")
                current_app.log(response)
                return response, error
    return response, error

def twitter_tweet():
    with current_app.connect() as con:
        tweet_id = request.args["tweet"]
        user_id = request.args["user_id"] if "user_id" in request.args else None
        if tweet_id in current_app.state["twitter"]["cache"]: #cache hit
            return current_app.state["twitter"]["cache"].pop(tweet_id)
        elif tweet_id in current_app.state["twitter"]["recache"]: #recache hit
            account, cursor = current_app.state["twitter"]["recache"][tweet_id]
            response, error = _request_media(con, account, user_id, cursor)
            if error is None and tweet_id in current_app.state["twitter"]["cache"]: return current_app.state["twitter"]["cache"].pop(tweet_id)
            else: current_app.log(f"tweet id {tweet_id} and user_id {user_id} missed cache!")
        
        #recache miss or error, try not to wait too long between querying the timeline and the tweets b/c this eats up the rate limit
        if user_id is not None:
            #get valid accounts for user & attempt to query
            accounts = _fetch_all(con, select_accounts_for_creator, (user_id,))
            valid_accounts = [account for account in accounts if account["validity"]]
            for account in valid_accounts:
                response, error = _request_tweet(con, account, tweet_id)
                if error is None:
                    return response
                else:
                    match error:
                        case 429:
                            continue
                        case "invisible":
                            continue
                        case "UserUnavailable":
                            return  {
                                "error code": str(error),
                                "note": "UserUnavailable error on tweet fetch w/ known account",
                                "error": str(response),
                                "account": {key: account[key] for key in account.keys()}
                            }, 500
                        case _:
                            current_app.log(f"{error} at {str(user_id)}, {request.args['cursor'] if 'cursor' in request.args else '(no cursor)'}")
                            return {
                                "error code": str(error),
                                "note": "other error on tweet fetch w/ known account",
                                "error": str(response),
                                "account": {key: account[key] for key in account.keys()}
                            }
            
            current_app.log(f"accounts for {user_id} blocked!")
    
            #the account we thought was valid is no longer valid, recheck all other accounts before giving up
            other_accounts = [account for account in accounts if not account["validity"]]
            for account in other_accounts:
                visibility, error = _request_visibility(con, account, user_id)
                if error is None:
                    if visibility["visible"]:
                        response, error = _request_tweet(con, account, tweet_id)
                        if error is None:
                            return response
                        else:
                            match error:
                                case 429:
                                    continue
                                case "invisible":
                                    continue
                                case _:
                                    current_app.log(f"{error} at {str(user_id)}, {request.args['cursor'] if 'cursor' in request.args else '(no cursor)'}")
                                    return {
                                        "error code": str(error),
                                        "note": "other error on tweet fetch trying other accounts",
                                        "error": str(response),
                                        "account": {key: account[key] for key in account.keys()}
                                    }, error
                else:
                    return {
                        "error code": str(error),
                        "note": "other error on visibility check for tweet fetch trying other accounts",
                        "error": str(response),
                        "account": {key: account[key] for key in account.keys()}
                    }, error
        
        print("Please pass the user id!")
        #no user id given, try all of them
        accounts = _fetch_all(con, select_all_accounts)
        for account in accounts:
            response, error = _request_tweet(con, account, tweet_id)
            if error is None:
                return response
            else:
                match error:
                    case 429:
                        continue
                    case "invisible":
                        continue
                    case "UserUnavailable":
                        return {
                        "error code": str(error),
                        "note": "UserUnavailable error on tweet fetch trying all accounts",
                        "error": str(response),
                        "account": {key: account[key] for key in account.keys()}
                    }
                    case _:
                        current_app.log(f"{error} at {user_id}, {request.args['cursor'] if 'cursor' in request.args else '(no cursor)'}")
                        return {
                            "error code": str(error),
                            "note": "other error on tweet fetch trying all accounts",
                            "error": str(response),
                            "account": {key: account[key] for key in account.keys()}
                        }, error