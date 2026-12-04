In your fetchmail configuration, you'll find a new list field `Folders to 
monitor`. Add your folders here in IMAP notation (usually something like
`INBOX.your_folder_name.your_subfolder_name`), choose a model to attach mails
to and a matching algorithm to use.

Exact mailaddress
-----------------

Fill in a field to search for the email address in `Field (model)`. For
partners, this would be `email`. Also fill in the header field from the email
to look at in `Field (email)`. If you want to match incoming mails from your
customers, this would be `from`. You can also list header fields, so to match
partners receiving this email, you might fill in `to,cc,bcc`.

Domain of email addresses
-------------------------

Match the domain of the email address(es) found in `Field (email)`. This would
attach a mail to `test1@example.com` to a record with `Field (model)` set to
`test2@example.com`. Given that this is a fuzzy match, you probably want to
check `Use 1st match`, because otherwise nothing happens if multiple possible
matches are found.

Odoo standard
-------------

This is stricly speaking no matching algorithm, but calls the model's standard
action on new incoming mail, which is usually creating a new record.

`Custom Values` sets what that record gets: a Python dictionary of field names
and values, for example `{'move_type': 'in_invoice'}` on a folder whose target
model is `Journal Entry`, so that the mail becomes a vendor bill and not a journal
entry. It is read as a literal and never run; text that is no dictionary is
refused when the folder is saved. Left empty, the model's own defaults apply.
Other algorithms do not create a record and do not use it.

The record is made by the scheduled fetch action, not by the user who edited the
folder, and the values are applied as that action does. For this reason the field
is for administrators only: folders can be edited by the users of the group
`base.group_system` and by no one else.

A folder that changes nothing in the mailbox
--------------------------------------------

To read a folder of a mailbox that people use, so that nothing in it changes,
check `Process Only Specified Folders` on the server (its INBOX is then not
pulled by Odoo at all) and set the folder to `Mark email as seen`: `Never`,
`Flag Non-Matching Emails` off, `Delete Matched Emails` off and no
`Archive Folder`. A folder set like this is opened read-only: mail is read
without being marked as seen, flagged, moved or deleted, and mail that its
owner marked as deleted stays where it is. Any other setting writes to the
mailbox as it says, and the folder is then opened for writing.

A folder that is not read again and again
-----------------------------------------

A folder that changes nothing in the mailbox has no mark that tells a pull which
mail is new, so every pull reads the whole folder, downloads every mail and drops
the ones that are attached already. Check `Fetch New Mail Only` on the folder to
read only what came after the last pull: the folder remembers the UID where the
unbroken run of mail it took ends (`Last UID`) with the `UIDVALIDITY` the server
gave (`UIDVALIDITY`) and asks the server for the UIDs above it. When the server
gives another `UIDVALIDITY` (or none) than the folder remembers, the UIDs mean
other mail: the folder is not read, it goes back to draft, the moment is kept
(`Stopped at`) and the pull says why in the log; reading it as usual would take
every mail in it for new. The first
pull, with nothing remembered yet, reads the folder as usual. A mail that
fails stops the run before it and is read again by the next pull. A mail that
always fails therefore holds the cursor, and the folder is read from that mail
on every pull, the mail after it too (it is not attached twice) until the mail is
dealt with: removed from the folder, or the cause of its failure removed. The one
exception is a mail that cannot be read because there is no reader for it (a
part of a type no content handler is registered for, or a charset no codec is
registered for): it fails at every pull, and the run does not stop before it.
The pull passes it to `_keep_unparsed_mail` (which by default only logs; inherit
it to keep the mail where people look) and the cursor goes past it. A pull does
not change the flags of a mail it passes this way (it fetches with
`BODY.PEEK[]` and sends the mailbox no command for it afterwards): a mail that
was unseen stays unseen and a mail that was seen stays seen. A mail that is
taken in is marked as `Mark email as seen` says. A reader can appear
later, with a new image or, for the few charsets that libraries of the image
register only when they are first imported, in a process that is already
running. The pull does not take such a mail again: attach it with `Attach Mail
Manually` once the reader is there. Until then the wizard opens with the other
mails of the folder and leaves that mail out, naming it in the log. Any other
failure, including memory, access, database and network errors and any parse
failure that is not one of these two, holds the cursor as before. The option is off by default, and `Attach Mail
Manually` does not use it.

A pull fetches a mail without marking it seen. `Mark email as seen`:
`Immediately on Fetch` marks it after the mail was taken in, as `After
Processing` does, so a mail that failed, or that was passed as one that cannot be
read, keeps the flag it had, and a failed mail that was unseen is read again by
`Fetch Unseen Only`.

The scheduled action `Mail: Fetchmail Service` pulls the folders of every
confirmed server, and so does `Fetch Now` on the server.
